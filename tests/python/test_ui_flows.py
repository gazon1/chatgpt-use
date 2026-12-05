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
from chatgpt_use.adapters.browser.project_ui import ProjectUi


def _deadline() -> float:
    """A deadline a few seconds away."""
    return time.monotonic() + 5.0


class FakeScripts:
    """A script port that answers from a script of steps."""

    def __init__(self, answers: dict[str, list[dict[str, Any]]]) -> None:
        self.answers = answers
        self.steps: list[str] = []

    async def __call__(self, script: str, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', script)
        assert found is not None, script
        step = found.group(1)
        self.steps.append(step)
        queue = self.answers.get(step)
        if not queue:
            return {"ok": False, "error": f"no answer for {step}"}
        return queue.pop(0) if len(queue) > 1 else queue[0]


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flows wait for the page; the tests do not."""
    monkeypatch.setattr(scripts_module, "STEP_WAIT", 0.0)


def test_the_project_flow_asks_the_page_through_one_port() -> None:
    port = FakeScripts({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})

    resolved = asyncio.run(ProjectUi(port).ensure_project("chatgpt-use", _deadline()))

    assert resolved == ("gizmo-1", False)
    assert port.steps == ["lookup"]


def test_a_project_that_the_page_does_not_show_is_not_created() -> None:
    """The list says the project is there, but it is not: nothing is created."""
    port = FakeScripts({"lookup": [{"ok": False, "error": "no project", "count": 0}]})

    resolved = asyncio.run(ProjectUi(port).ensure_project("chatgpt-use", _deadline()))

    assert resolved is None
    assert "open_new" not in port.steps


def test_the_rename_flow_asks_the_page_through_one_port() -> None:
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True}],
            "commit": [{"ok": True}],
            "read": [{"title": "#3373"}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is True
    assert port.steps == ["menu", "rename", "set", "commit", "read"]


def test_a_title_the_page_does_not_show_is_not_a_rename() -> None:
    port = FakeScripts(
        {
            "menu": [{"ok": True}],
            "rename": [{"ok": True}],
            "set": [{"ok": True}],
            "commit": [{"ok": True}],
            "read": [{"title": "old name"}],
        }
    )

    renamed = asyncio.run(ConversationTitleUi(port).rename("#3373", "convo-1", _deadline()))

    assert renamed is False
