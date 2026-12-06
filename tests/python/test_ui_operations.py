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

from chatgpt_use.adapters.browser import scripts as scripts_module
from chatgpt_use.adapters.browser.conversation_title import ConversationTitleUi
from chatgpt_use.adapters.browser.project_ui import ProjectUi

#: The proof a step sends with the control it chose.
PROOF = {"found": True, "unique": True, "owner": "the conversation", "why": "the only one"}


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

    async def __call__(self, script: str, timeout: float) -> Any:
        step = re.search(r'step: "([a-z_]+)"', script)
        assert step is not None, script
        op = re.search(r'op: "([a-z0-9]*)"', script)
        assert op is not None, script
        self.steps.append(step.group(1))
        self.ops.append(op.group(1))
        queue = self.answers.get(step.group(1))
        if not queue:
            return {"ok": False, "error": f"no answer for {step.group(1)}"}
        return queue.pop(0) if len(queue) > 1 else queue[0]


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

    assert asyncio.run(ui.ensure_project("chatgpt-use", _deadline())) == ("gizmo-1", False)
    assert asyncio.run(ui.ensure_project("chatgpt-use", _deadline())) == ("gizmo-1", False)

    assert len(set(port.ops)) == 2, "the two workflows shared one operation"
    assert port.steps == ["lookup", "cleanup", "lookup", "cleanup"]


def test_one_conversation_in_two_projects_is_two_operations() -> None:
    """The same conversation, filed into two projects, is two operations.

    The conversation's id is the same in both, and so is the name of the
    menu step -- but the operation's id is not, so the second filing does
    not mistake the first one's press for its own.
    """
    port = RecordingPort(
        {
            "member": [
                {"ok": True, "member": False, "state": "not_member"},
                {"ok": True, "member": True, "state": "member"},
                {"ok": True, "member": False, "state": "not_member"},
                {"ok": True, "member": True, "state": "member"},
            ],
            "menu": [{"ok": True}],
            "move": [{"ok": True}],
            "pick": [{"ok": True, "count": 1}],
        }
    )
    ui = ProjectUi(port)

    assert asyncio.run(ui.file_into_project("convo-1", "gizmo-1", "chatgpt-use", _deadline()))
    assert asyncio.run(ui.file_into_project("convo-1", "gizmo-2", "chatgpt-use", _deadline()))

    assert len(set(port.ops)) == 2, "the two filings shared one operation"
    assert port.steps.count("menu") == 2, "the second filing asked for its own menu"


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
                    "act": {"selector": '[data-cgu-target="a1"]', "action": "click"},
                    "evidence": dict(PROOF, visible=False),
                }
            ]
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port, None, click).rename("#3373", "c", _deadline()))

    assert renamed is False
    assert clicks == [], "a control the page cannot see was pressed anyway"
