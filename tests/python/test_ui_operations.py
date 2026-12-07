"""The context of one UI operation (issue #70, #71).

Every public call of the two UI flows is ONE operation: it has its own id,
its own state on the page and its own cleanup. These tests hold that
boundary -- the operations of two runs do not share their state, and one
run's cleanup does not take another run's state with it.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import pytest

from chatgpt_use.adapters.browser import conversation_title as conversation_title_module
from chatgpt_use.adapters.browser import scripts as scripts_module
from chatgpt_use.adapters.browser.conversation_title import ConversationTitleUi
from chatgpt_use.adapters.browser.project_ui import ProjectUi
from chatgpt_use.adapters.browser.scripts import MIN_BUDGET
from chatgpt_use.adapters.browser.ui_steps import CLEANUP_BUDGET, STALE_LIMIT, UiOperation
from chatgpt_use.domain.errors import AppError

#: The selector of a target, with the operation's id in it. The id is
#: random, so the answers write a placeholder and the port fills in the
#: id of the operation the call belonged to.
TARGET = '[data-cgu-target="a{op}-1"]'


def proof(selector: str, **overrides: Any) -> dict[str, Any]:
    """The proof of the control a step chose."""
    found = {
        "found": True,
        "unique": True,
        "visible": True,
        "owner": "the conversation",
        "why": "the only one",
        "selector": selector,
    }
    found.update(overrides)
    return found


def _deadline() -> float:
    """A deadline a few seconds away."""
    return time.monotonic() + 5.0


class RecordingPort:
    """A script port that answers from a script of steps, and remembers.

    It records the step of every call and the operation the call belonged
    to: the operation's id is baked into the script, so the page can tell
    the operations apart -- and so can this port.
    """

    def __init__(self, answers: dict[str, list[dict[str, Any]]]) -> None:
        self.answers = answers
        self.steps: list[str] = []
        #: The operation every call belonged to, in order.
        self.ops: list[str] = []
        #: The budget every call was given, in order.
        self.budgets: list[float] = []

    async def __call__(self, script: str, timeout: float) -> Any:
        step = re.search(r'step: "([a-z_]+)"', script)
        assert step is not None, script
        op = re.search(r'op: "([a-z0-9]*)"', script)
        assert op is not None, script
        self.steps.append(step.group(1))
        self.ops.append(op.group(1))
        self.budgets.append(timeout)
        queue = self.answers.get(step.group(1))
        if not queue:
            return {"ok": False, "error": f"no answer for {step.group(1)}"}
        return _with_op(queue.pop(0) if len(queue) > 1 else queue[0], op.group(1))


def _with_op(answer: Any, op_id: str) -> Any:
    """Put the operation's id into the selectors the answer names.

    A selector of another operation is never pressed, so the answers
    write a placeholder and the port fills in the id of the operation the
    call belonged to.
    """
    if isinstance(answer, dict):
        return {key: _with_op(value, op_id) for key, value in answer.items()}
    if isinstance(answer, list):
        return [_with_op(value, op_id) for value in answer]
    if isinstance(answer, str):
        return answer.replace("{op}", op_id)
    return answer


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flows wait for the page; the tests do not."""
    monkeypatch.setattr(scripts_module, "STEP_WAIT", 0.0)


def _rename_answers() -> dict[str, list[dict[str, Any]]]:
    """The answers of a rename that goes through."""
    return {
        "menu": [{"ok": True}],
        "rename": [{"ok": True}],
        "set": [{"ok": True, "value": "#3373"}],
        "commit": [{"ok": True, "enter": False}],
        "read": [{"title": "#3373"}],
    }


def test_two_renames_in_a_row_are_two_operations() -> None:
    """A second rename in the same tab starts from nothing.

    The first rename's state belongs to the first rename: the second one
    does not read it, and does not answer "already done" because of it.
    """
    port = RecordingPort(_rename_answers())
    ui = ConversationTitleUi(port)

    assert asyncio.run(ui.rename("#3373", "convo-1", _deadline())) is True
    assert asyncio.run(ui.rename("#3373", "convo-1", _deadline())) is True

    assert len(set(port.ops)) == 2, "the two renames shared one operation"
    assert port.ops[:6] == [port.ops[0]] * 6, "the cleanup left its own operation"
    assert port.ops[6:] == [port.ops[6]] * 6, "the second rename is one operation of its own"


def test_two_project_workflows_in_a_row_are_two_operations() -> None:
    """The same is true of the Project flow."""
    port = RecordingPort({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})
    ui = ProjectUi(port)

    first = asyncio.run(ui.ensure_project("chatgpt-use", _deadline()))
    second = asyncio.run(ui.ensure_project("chatgpt-use", _deadline()))

    assert first.id == "gizmo-1"
    assert second.id == "gizmo-1"

    assert len(set(port.ops)) == 2, "the two workflows shared one operation"
    assert port.steps == ["lookup", "cleanup", "lookup", "cleanup"]


def test_a_rename_that_failed_does_not_stop_the_next_one() -> None:
    """A failed operation leaves nothing behind that stops the next one."""
    port = RecordingPort(_rename_answers())
    ui = ConversationTitleUi(port)

    # The first rename fails: the page has no menu of the conversation's own.
    port.answers["menu"] = [{"ok": False, "error": "the conversation has no menu of its own"}]
    assert asyncio.run(ui.rename("#3373", "convo-1", _deadline())) is False

    # The second one goes through.
    port.answers["menu"] = [{"ok": True}]
    assert asyncio.run(ui.rename("#3373", "convo-1", _deadline())) is True

    assert port.steps == ["menu", "cleanup", "menu", "rename", "set", "commit", "read", "cleanup"]


def test_an_operation_gives_its_state_back_even_when_it_failed() -> None:
    """The cleanup is asked even when the operation gave up."""
    port = RecordingPort({"menu": [{"ok": False, "error": "no menu of its own"}]})

    assert asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline())) is False

    assert port.steps == ["menu", "cleanup"]
    assert port.ops[0] == port.ops[1], "the cleanup cleaned up somebody else's state"


def test_an_operation_that_ran_out_of_time_still_gives_its_state_back() -> None:
    """The cleanup is asked even when the deadline is gone.

    The cleanup presses nothing: it only takes back the names the
    operation left on the page. An operation that expired with its state
    still in the page's global object would leave it there for as long as
    the tab lives, and every expired operation would leave another entry
    and another set of markers behind.
    """
    port = RecordingPort({"menu": [{"ok": True}]})

    spent = asyncio.run(
        ConversationTitleUi(port).rename("#3373", "convo-1", time.monotonic() - 1.0)
    )

    assert spent is False
    assert port.steps == ["cleanup"], "the operation did not give its state back"


def test_the_cleanup_gets_a_budget_of_its_own() -> None:
    """The cleanup is bounded, and it is not the deadline of the work.

    The cleanup may not outlive the run that asked for it, and it may
    not take the budget of the operation: a step of the flow that is
    still working gets what is left of the deadline, and the cleanup gets
    a short budget of its own.
    """
    port = RecordingPort({"menu": [{"ok": True}]})

    assert asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline())) is False

    cleanup = port.budgets[-1]
    assert cleanup == CLEANUP_BUDGET, "the cleanup did not get the budget of its own"
    assert cleanup <= 5.0, "the cleanup may not outlive the run that asked for it"


def test_a_cleanup_that_cannot_ask_the_page_does_not_fail_the_operation() -> None:
    """A browser that cannot answer leaves the markers, and the run goes on.

    The cleanup is not the work of the operation: an operation that is
    over is over whether the page answered or not. The markers stay where
    they are -- every one of them carries the id of the operation that
    made it, so the next operation does not take it for its own -- and
    the Python side holds no reference to them.
    """

    class BrokenPort(RecordingPort):
        async def __call__(self, script: str, timeout: float) -> Any:
            if 'step: "cleanup"' in script:
                self.steps.append("cleanup")
                raise OSError("the browser is gone")
            return await super().__call__(script, timeout)

    port = BrokenPort({"menu": [{"ok": True}]})

    assert asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline())) is False

    assert port.steps[-1] == "cleanup", "the cleanup was not asked"


def test_a_cleanup_the_page_never_answers_is_named_in_the_next_one() -> None:
    """A cleanup that did not reach the page is tried again by name.

    The page still holds the state of the operation and its markers, and
    the tab lives long: the next operation names the ones that are known
    to be over, so the page can take them back. Only the named ones are
    named -- an operation that may still be running is not touched.
    """
    scripts: list[str] = []

    class BrokenPort(RecordingPort):
        async def __call__(self, script: str, timeout: float) -> Any:
            scripts.append(script)
            if 'step: "cleanup"' in script:
                self.steps.append("cleanup")
                raise OSError("the browser is gone")
            return await super().__call__(script, timeout)

    port = BrokenPort({"menu": [{"ok": True}]})
    ui = ConversationTitleUi(port)

    asyncio.run(ui.rename("#3373", "convo-1", _deadline()))
    first = port.ops[0]
    asyncio.run(ui.rename("#3373", "convo-1", _deadline()))

    cleanups = [script for script in scripts if 'step: "cleanup"' in script]
    assert cleanups, "the cleanup was not asked"
    assert f'stale: "{first}"' in cleanups[-1], cleanups[-1]
    assert f'stale: "{first}"' not in cleanups[0], (
        "the first cleanup named an operation that was not over"
    )


def test_a_cleanup_that_reaches_the_page_clears_the_names_it_carried() -> None:
    """A cleanup the page answered takes the names with it.

    The page took the state back, so the next cleanup has nothing left to
    name: the list of the expired operations is empty again.
    """
    scripts: list[str] = []

    class FlakyPort(RecordingPort):
        async def __call__(self, script: str, timeout: float) -> Any:
            scripts.append(script)
            if 'step: "cleanup"' in script and len(scripts) == 2:
                self.steps.append("cleanup")
                raise OSError("the browser is gone")
            return await super().__call__(script, timeout)

    port = FlakyPort({"menu": [{"ok": True}]})
    ui = ConversationTitleUi(port)

    asyncio.run(ui.rename("#3373", "convo-1", _deadline()))
    asyncio.run(ui.rename("#3373", "convo-1", _deadline()))
    asyncio.run(ui.rename("#3373", "convo-1", _deadline()))

    cleanups = [script for script in scripts if 'step: "cleanup"' in script]
    assert len(cleanups) == 3, cleanups
    assert 'stale: ""' in cleanups[-1], cleanups[-1]


def test_the_names_of_the_expired_operations_are_never_dropped() -> None:
    """A name that is dropped is a state the page holds for ever.

    The page still holds the state of every operation whose cleanup did
    not reach it, and only a name can make the page give it back. So
    the names are not trimmed: the list grows to the limit -- and the
    run stops there, rather than forgetting what is left.
    """
    scripts: list[str] = []

    class BrokenPort(RecordingPort):
        async def __call__(self, script: str, timeout: float) -> Any:
            scripts.append(script)
            if 'step: "cleanup"' in script:
                self.steps.append("cleanup")
                raise OSError("the browser is gone")
            return await super().__call__(script, timeout)

    port = BrokenPort({"menu": [{"ok": True}]})
    ui = ConversationTitleUi(port)

    for _ in range(STALE_LIMIT):
        asyncio.run(ui.rename("#3373", "convo-1", _deadline()))

    with pytest.raises(AppError) as raised:
        asyncio.run(ui.rename("#3373", "convo-1", _deadline()))

    assert "reload the page" in raised.value.message, raised.value.message
    cleanups = [script for script in scripts if 'step: "cleanup"' in script]
    names = cleanups[-1].split('stale: "')[1].split('"')[0].split(",")
    assert len(names) == STALE_LIMIT, names
    assert len(set(names)) == STALE_LIMIT, "a name was dropped"


def test_the_state_of_the_expired_operations_is_taken_back_when_the_page_answers() -> None:
    """The page that answers again takes back the state of all of them.

    The run that finds the limit asks the page for the state of every
    operation that is over -- and only those -- and the page takes it
    back. The run goes on, and the next cleanup carries no names.
    """
    scripts: list[str] = []

    class FlakyPort(RecordingPort):
        broken = True

        async def __call__(self, script: str, timeout: float) -> Any:
            scripts.append(script)
            if 'step: "cleanup"' in script and self.broken:
                self.steps.append("cleanup")
                raise OSError("the browser is gone")
            return await super().__call__(script, timeout)

    port = FlakyPort(_rename_answers())
    ui = ConversationTitleUi(port)

    for _ in range(STALE_LIMIT):
        asyncio.run(ui.rename("#3373", "convo-1", _deadline()))

    port.broken = False
    assert asyncio.run(ui.rename("#3373", "convo-1", _deadline())) is True

    cleanups = [script for script in scripts if 'step: "cleanup"' in script]
    swept = cleanups[-2]
    names = swept.split('stale: "')[1].split('"')[0].split(",")
    assert len(set(names)) == STALE_LIMIT, names
    assert 'stale: ""' in cleanups[-1], cleanups[-1]


def test_a_control_the_page_cannot_see_is_not_pressed() -> None:
    """A control that is on the page but out of the user's reach is not pressed."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    port = RecordingPort(
        {
            "menu": [
                {
                    "ok": False,
                    "act": {"selector": TARGET, "action": "click"},
                    "evidence": proof(TARGET, visible=False),
                }
            ]
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "c", _deadline()))

    assert renamed is False
    assert clicks == [], "a control the page cannot see was pressed anyway"


def _menu_with(target: str, evidence: dict[str, Any]) -> RecordingPort:
    """A port whose menu step hands the browser one target."""
    return RecordingPort(
        {
            "menu": [
                {
                    "ok": False,
                    "act": {"selector": target, "action": "click"},
                    "evidence": evidence,
                }
            ]
        }
    )


def test_a_target_of_another_operation_is_not_pressed() -> None:
    """A selector of another operation is not this operation's control.

    The operation's id is in the name of every target it leaves on the
    page, so a control of another operation cannot be picked up by
    accident -- and a target that says so is not pressed.
    """
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    # A target of a different operation: its name carries another id.
    other = '[data-cgu-target="a' + "elsewhere" + '1-1"]'
    port = _menu_with(other, proof(other))

    renamed = asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "c", _deadline()))

    assert renamed is False
    assert clicks == [], "a control of another operation was pressed"


def test_a_proof_of_another_control_is_not_pressed() -> None:
    """The proof has to be about the control the action names.

    A page that proves one control and hands over another has proved
    nothing about the control that is about to be pressed.
    """
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    port = _menu_with(TARGET, proof('[data-cgu-target="a{op}-2"]'))

    renamed = asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "c", _deadline()))

    assert renamed is False
    assert clicks == [], "a control without a proof of its own was pressed"


def test_a_target_without_an_owner_is_not_pressed() -> None:
    """A control nobody owns is not pressed."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    port = _menu_with(TARGET, proof(TARGET, owner=""))

    renamed = asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "c", _deadline()))

    assert renamed is False
    assert clicks == [], "a control without an owner was pressed"


def test_a_target_without_a_visible_proof_is_not_pressed() -> None:
    """A proof that does not say the control is on the screen is no proof."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    evidence = proof(TARGET)
    del evidence["visible"]
    port = _menu_with(TARGET, evidence)

    renamed = asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "c", _deadline()))

    assert renamed is False
    assert clicks == [], "a control the page did not show was pressed"


def test_a_target_without_a_proof_of_identity_is_not_pressed() -> None:
    """A proof that says nothing about the identification is no proof."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    evidence = proof(TARGET)
    del evidence["why"]
    port = _menu_with(TARGET, evidence)

    renamed = asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "c", _deadline()))

    assert renamed is False
    assert clicks == [], "a control without a proof of its identity was pressed"


def test_a_change_with_less_than_the_floor_is_not_started() -> None:
    """A change is not started with a budget the browser cannot take.

    The browser adapter raises every budget below the floor to it, so a
    change that is started with less than the floor runs past the deadline
    it was given. A deadline that is nearly gone starts no change at all:
    neither the step, nor anything the user could see. The cleanup is
    still asked -- it presses nothing, and it only takes back the names
    the operation left on the page.
    """
    port = RecordingPort({"menu": [{"ok": True}]})

    renamed = asyncio.run(
        ConversationTitleUi(port).rename("#3373", "convo-1", time.monotonic() + MIN_BUDGET / 2)
    )

    assert renamed is False
    assert port.steps == ["cleanup"], "the page was asked to change something it had no time for"


def test_a_press_with_less_than_the_floor_is_not_made() -> None:
    """A press that would be raised to the floor is not made at all."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    async def run(script: str, timeout: float) -> Any:
        return {}

    op = UiOperation(
        operation_id="op1",
        deadline=time.monotonic() + MIN_BUDGET / 2,
        run=run,
        render=lambda step, op_id, cfg: "",
        click=click,
    )

    pressed = asyncio.run(
        op.press_target(
            {"selector": '[data-cgu-target="aop1-1"]'},
            proof('[data-cgu-target="aop1-1"]'),
        )
    )

    assert pressed is False
    assert clicks == [], "a control was pressed with a budget below the floor"


def _enter_answers() -> dict[str, list[dict[str, Any]]]:
    """The answers of a rename that is saved with an Enter."""
    field = '[data-cgu-target="a{op}-name"]'
    return {
        "menu": [{"ok": True}],
        "rename": [{"ok": True}],
        "set": [{"ok": True, "value": "#3373"}],
        "commit": [
            {
                "ok": True,
                "enter": True,
                "selector": field,
                "evidence": proof(field),
            }
        ],
        "read": [{"title": "#3373"}],
    }


def test_the_enter_is_pressed_with_the_budget_that_was_measured_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget of the Enter is measured once and handed over as it is.

    A budget that is measured twice may be spent in between: the second
    measurement is what the browser is asked for, and a budget below the
    floor is raised to it -- so the Enter would land after the deadline.
    """
    presses: list[tuple[str, float, str]] = []
    measured: list[float] = []

    async def press(key: str, timeout: float, selector: str) -> None:
        presses.append((key, timeout, selector))

    def counting_left(deadline: float) -> float:
        measured.append(deadline)
        return 0.2 if len(measured) == 1 else 0.0

    monkeypatch.setattr(conversation_title_module, "left", counting_left)
    port = RecordingPort(_enter_answers())

    renamed = asyncio.run(ConversationTitleUi(port, press).rename("#3373", "convo-1", _deadline()))

    assert renamed is True
    assert len(presses) == 1, presses
    assert presses[0][1] == 0.2, "the Enter was pressed with a budget measured twice"


def test_an_enter_with_less_than_the_floor_is_not_pressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Enter that would be raised to the floor is not pressed at all."""
    presses: list[tuple[str, float, str]] = []

    async def press(key: str, timeout: float, selector: str) -> None:
        presses.append((key, timeout, selector))

    monkeypatch.setattr(conversation_title_module, "left", lambda deadline: MIN_BUDGET / 2)
    port = RecordingPort(_enter_answers())

    renamed = asyncio.run(ConversationTitleUi(port, press).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
    assert presses == [], "the Enter was pressed with a budget below the floor"
