"""The two UI operations, driven through the page's script port.

They are separate modules now — #70's Project flow and #71's rename flow —
and neither opens a browser: both take the port that runs a script and the
deadline of the operation they belong to. These tests hold that boundary:
the port is all a flow gets, and the flow is what decides.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

import pytest

from chatgpt_use.adapters.browser import scripts as scripts_module
from chatgpt_use.adapters.browser.conversation_title import ConversationTitleUi
from chatgpt_use.adapters.browser.project_ui import Creation, ProjectUi
from chatgpt_use.domain.errors import AppError, ErrorKind


#: The proof a step sends with the control it chose. The flow checks it
#: before the browser presses anything: a mutation without a proof of what
#: it mutates is a mutation of the wrong object.
def proof(selector: str, **overrides: Any) -> dict[str, Any]:
    """The proof of the control a step chose.

    The proof is about THAT control: the same selector, a proven owner, a
    reason why the identification is trustworthy, and a control that is on
    the screen. A proof that names another control is not a proof of this
    one, and the browser presses nothing.
    """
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


#: The selector of a target, with the operation's id in it. The id is
#: random, so the answers write a placeholder and the port fills in the
#: id of the operation the call belonged to.
TARGET = '[data-cgu-target="a{op}-1"]'
#: The next target of the same operation.
TARGET2 = '[data-cgu-target="a{op}-2"]'


def _deadline() -> float:
    """A deadline a few seconds away."""
    return time.monotonic() + 5.0


class FakeScripts:
    """A script port that answers from a script of steps."""

    def __init__(
        self,
        answers: dict[str, list[dict[str, Any]]],
        sleeps: dict[str, float] | None = None,
    ) -> None:
        self.answers = answers
        #: How long a step takes to answer: a step that burns the budget
        #: makes the next step start too late.
        self.sleeps = sleeps or {}
        self.steps: list[str] = []
        #: The timeout every step was given, in order.
        self.timeouts: list[float] = []
        #: The operation every call belonged to, in order.
        self.ops: list[str] = []

    async def __call__(self, script: str, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', script)
        assert found is not None, script
        step = found.group(1)
        op = re.search(r'op: "([a-z0-9]*)"', script)
        assert op is not None, script
        self.steps.append(step)
        self.ops.append(op.group(1))
        self.timeouts.append(timeout)
        delay = self.sleeps.get(step)
        if delay:
            await asyncio.sleep(delay)
        queue = self.answers.get(step)
        if not queue:
            return {"ok": False, "error": f"no answer for {step}"}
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


def test_the_project_flow_asks_the_page_through_one_port() -> None:
    port = FakeScripts({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})

    outcome = asyncio.run(ProjectUi(port).ensure_project("chatgpt-use", _deadline()))

    assert outcome.id == "gizmo-1"
    assert outcome.creation is Creation.NOT_CREATED
    assert port.steps == ["lookup", "cleanup"], "the operation gives its state back"


def test_a_project_that_the_page_does_not_show_is_not_created() -> None:
    """The list says the project is there, but it is not: nothing is created."""
    port = FakeScripts({"lookup": [{"ok": False, "error": "no project", "count": 0}]})

    outcome = asyncio.run(ProjectUi(port).ensure_project("chatgpt-use", _deadline()))

    assert outcome.id == ""
    assert outcome.creation is Creation.UNKNOWN
    assert "open_new" not in port.steps


def test_the_rename_flow_asks_the_page_through_one_port() -> None:
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [{"ok": True}],
            "read": [{"title": "#3373"}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is True
    assert port.steps == ["menu", "rename", "set", "commit", "read", "cleanup"]


def test_a_title_the_page_does_not_show_is_not_a_rename() -> None:
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [{"ok": True}],
            "read": [{"title": "old name"}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is False


def test_a_title_the_page_rewrote_is_not_a_rename() -> None:
    """The page holds another title: the save control is not pressed."""
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "something else"}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
    assert "commit" not in port.steps, "the title was saved with another title"


def test_a_title_the_page_does_not_report_is_not_a_rename() -> None:
    """A step that says nothing about the value it set is not a success."""
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
    assert "commit" not in port.steps, "the title was saved without the title that was asked for"


def test_a_name_the_page_rewrote_is_not_a_project() -> None:
    """The page holds another name: the create control is not pressed."""
    port = FakeScripts(
        {
            "lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}],
            "open_new": [{"ok": True}],
            "name_field": [{"ok": True, "value": "chatgpt-use DEV"}],
        }
    )

    outcome = asyncio.run(ProjectUi(port).ensure_project("chatgpt-use", _deadline()))

    assert outcome.id == ""
    assert "confirm" not in port.steps, "the project was created with another name"


# -- the two answers a step can give -----------------------------------------


def test_a_step_that_touched_nothing_is_asked_again() -> None:
    """A `wait` answer means nothing was clicked, so asking again is safe."""
    port = FakeScripts(
        {
            "menu": [
                {"ok": False, "error": "the page has no entry", "wait": True},
                {"ok": True},
            ],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [{"ok": True, "enter": False}],
            "read": [{"title": "#3373"}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is True
    assert port.steps == ["menu", "menu", "rename", "set", "commit", "read", "cleanup"]


def test_a_step_that_may_have_clicked_is_not_asked_again() -> None:
    """A step that fails outright may have clicked: a second click would do it twice."""
    port = FakeScripts(
        {"menu": [{"ok": False, "error": "the conversation has no menu of its own"}]}
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
    assert port.steps == ["menu", "cleanup"], "the failed step must not be tried again"


def test_a_rename_without_a_save_control_is_saved_by_a_real_enter() -> None:
    """The Enter is pressed through the browser, not faked inside the page."""
    pressed: list[tuple[str, str]] = []

    async def press(key: str, timeout: float, selector: str) -> None:
        pressed.append((key, selector))

    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [
                {
                    "ok": True,
                    "enter": True,
                    "selector": TARGET,
                    "evidence": proof(TARGET),
                }
            ],
            "read": [{"title": "#3373"}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port, press).rename("#3373", "convo-1", _deadline()))

    assert renamed is True
    assert pressed == [("Enter", f'[data-cgu-target="a{port.ops[0]}-1"]')], (
        "the Enter went to the named field"
    )


def test_a_rename_that_needs_a_key_and_cannot_press_one_is_not_a_rename() -> None:
    """Without a key port no key is pressed, so the title did not change."""
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [
                {
                    "ok": True,
                    "enter": True,
                    "selector": TARGET,
                    "evidence": proof(TARGET),
                }
            ],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
    assert port.steps == [
        "menu",
        "rename",
        "set",
        "commit",
        "cleanup",
    ], "the title is not read back"


def test_a_rename_with_a_save_control_does_not_press_a_key() -> None:
    """The dialog's own save control saves it, so no key press is needed."""
    pressed: list[str] = []
    clicks: list[str] = []

    async def press(key: str, timeout: float, selector: str) -> None:
        pressed.append(key)

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [
                {
                    "ok": False,
                    "act": {"selector": TARGET, "action": "click"},
                    "evidence": proof(TARGET),
                },
                {"ok": True, "enter": False},
            ],
            "read": [{"title": "#3373"}],
        }
    )

    renamed = asyncio.run(
        ConversationTitleUi(port, press, click).rename("#3373", "convo-1", _deadline())
    )

    assert renamed is True
    assert pressed == []
    assert clicks == [f'[data-cgu-target="a{port.ops[0]}-1"]'], (
        "the browser pressed the dialog's own save control"
    )


# -- the deadline is absolute -----------------------------------------------


def test_a_deadline_that_is_gone_stops_the_rename() -> None:
    """The rename entry is not taken once the budget is spent.

    The cleanup IS taken: it presses nothing, it only takes back the names
    the operation left on the page. What it leaves behind is safe either
    way -- every target and every popup carries the id of the operation
    that made it -- but an operation that expires with its state still in
    the page's global object would leave it there for as long as the tab
    lives.
    """
    port = FakeScripts({"menu": [{"ok": True}]}, sleeps={"menu": 0.1})

    renamed = asyncio.run(
        ConversationTitleUi(port).rename("#3373", "convo-1", time.monotonic() + 0.15)
    )

    assert renamed is False
    assert port.steps == ["menu", "cleanup"], "the page was changed after the deadline was gone"


def test_a_deadline_that_is_gone_between_the_steps_stops_the_next_one() -> None:
    """A timeout between the steps means the next step does not run."""
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [{"ok": True, "enter": False}],
            "read": [{"title": "#3373"}],
        },
        sleeps={"set": 0.1},
    )

    renamed = asyncio.run(
        ConversationTitleUi(port).rename("#3373", "convo-1", time.monotonic() + 0.05)
    )

    assert renamed is False
    assert "commit" not in port.steps, "the title was committed after the deadline"


def test_a_step_is_never_given_more_than_what_is_left() -> None:
    """The browser gets the rest of the budget, not a floor of its own.

    The cleanup is the one exception: it is not work, it is giving back
    what the operation left on the page, and it has a short budget of its
    own.
    """
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [{"ok": True, "enter": False}],
            "read": [{"title": "#3373"}],
        }
    )

    asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", time.monotonic() + 0.2))

    work = [t for step, t in zip(port.steps, port.timeouts, strict=True) if step != "cleanup"]
    assert work
    assert max(work) <= 0.2, f"a step was given a budget of its own: {port.timeouts}"


# -- the browser is the one that presses ------------------------------------


def test_a_control_the_browser_pressed_continues_its_step() -> None:
    """The page names the control; the browser presses it; the step goes on."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    port = FakeScripts(
        {
            "menu": [
                {
                    "ok": False,
                    "act": {"selector": TARGET, "action": "click"},
                    "evidence": proof(TARGET),
                },
                {"ok": True},
            ],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [{"ok": True, "enter": False}],
            "read": [{"title": "#3373"}],
        }
    )

    renamed = asyncio.run(
        ConversationTitleUi(port, None, click).rename("#3373", "convo-1", _deadline())
    )

    assert renamed is True
    assert clicks == [f'[data-cgu-target="a{port.ops[0]}-1"]'], (
        "the browser pressed the control the page chose"
    )
    assert port.steps == ["menu", "menu", "rename", "set", "commit", "read", "cleanup"]


def test_a_control_the_browser_refused_is_not_pressed_again() -> None:
    """A browser that refuses says so, and the control is not pressed twice."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)
        raise AppError(ErrorKind.error, "the control is covered")

    port = FakeScripts(
        {
            "menu": [
                {
                    "ok": False,
                    "act": {"selector": TARGET, "action": "click"},
                    "evidence": proof(TARGET),
                }
            ],
        }
    )

    with pytest.raises(AppError):
        asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "convo-1", _deadline()))

    assert clicks == [f'[data-cgu-target="a{port.ops[0]}-1"]'], (
        "the control was pressed a second time"
    )


def test_a_step_that_has_no_browser_to_press_it_fails() -> None:
    """Without a browser to press it, the step changes nothing and is not retried."""
    port = FakeScripts(
        {
            "menu": [
                {
                    "ok": False,
                    "act": {"selector": TARGET, "action": "click"},
                    "evidence": proof(TARGET),
                }
            ],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
    assert port.steps == ["menu", "cleanup"], "the step was asked again after the press"


def test_the_project_controls_are_pressed_by_the_browser() -> None:
    """The create control and the dialog's own create control are the browser's."""
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    port = FakeScripts(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ],
            "open_new": [
                {
                    "ok": False,
                    "act": {"selector": TARGET, "action": "click"},
                    "evidence": proof(TARGET),
                },
                {"ok": True},
            ],
            "name_field": [{"ok": True, "value": "chatgpt-use"}],
            "confirm": [
                {
                    "ok": False,
                    "act": {"selector": TARGET2, "action": "click"},
                    "evidence": proof(TARGET2),
                },
                {"ok": True},
            ],
        }
    )

    outcome = asyncio.run(ProjectUi(port, click).ensure_project("chatgpt-use", _deadline()))

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.CREATED
    assert clicks == [
        f'[data-cgu-target="a{port.ops[0]}-1"]',
        f'[data-cgu-target="a{port.ops[0]}-2"]',
    ]


def test_a_target_the_page_did_not_prove_is_not_pressed() -> None:
    """A control without a proof of what it is is not pressed at all.

    The page names the control and the browser presses it -- but only when
    the page also said that this control is the one it means. A mutation
    without a proof of identity is a mutation of the wrong object.
    """
    clicks: list[str] = []

    async def click(selector: str, timeout: float) -> None:
        clicks.append(selector)

    port = FakeScripts(
        {
            "menu": [
                {
                    "ok": False,
                    "act": {"selector": TARGET, "action": "click"},
                    "evidence": {"found": False, "unique": False, "kind": "ownership_unproven"},
                }
            ],
        }
    )

    renamed = asyncio.run(
        ConversationTitleUi(port, None, click).rename("#3373", "convo-1", _deadline())
    )

    assert renamed is False
    assert clicks == [], "a control that was not proved was pressed anyway"


def test_an_enter_the_page_did_not_prove_is_not_pressed() -> None:
    """The Enter is a mutation too: its field has to be proved as well."""
    pressed: list[str] = []

    async def press(key: str, timeout: float, selector: str) -> None:
        pressed.append(key)

    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True, "value": "#3373"}],
            "commit": [
                {
                    "ok": True,
                    "enter": True,
                    "selector": TARGET,
                    "evidence": {"found": False, "unique": False, "kind": "not_found"},
                }
            ],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port, press).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
    assert pressed == [], "a field that was not proved was typed into anyway"
