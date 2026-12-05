"""The Project operations, through the page's own controls (issue #70).

The DOM fixtures live in scripts/dom-fixtures.mjs; what is tested here is
the flow around them: the lookup that must not pick a similar name, the
creation that must reuse an existing project, the filing that must be
verified, and the failures that must happen before the prompt is sent.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.browser import page as page_module
from chatgpt_use.adapters.browser import scripts as scripts_module
from chatgpt_use.adapters.browser.conversation import Conversation, enter_project
from chatgpt_use.adapters.browser.page import ChromeUsePage
from chatgpt_use.adapters.browser.turn import TurnRunner
from chatgpt_use.domain.errors import AppError, Submitted
from chatgpt_use.domain.turn import Deadline

#: Where the page's own scripts live: the probes in `js/` and the two
#: UI flows' scripts in `ui/`.
JS_DIRS = [Path(page_module.__file__).parent / "js", Path(page_module.__file__).parent / "ui"]


class FakeChrome:
    """A page that answers the project steps from a script."""

    def __init__(self, answers: dict[str, list[dict[str, Any]]]) -> None:
        self.answers = answers
        self.steps: list[str] = []

    async def eval(self, js: str, *, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', js)
        assert found is not None, js
        step = found.group(1)
        self.steps.append(step)
        queue = self.answers.get(step)
        if not queue:
            return {"ok": False, "error": f"no answer for {step}"}
        return queue.pop(0) if len(queue) > 1 else queue[0]


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flow waits for the page; the tests do not."""
    monkeypatch.setattr(scripts_module, "STEP_WAIT", 0.0)


def test_an_existing_project_is_reused_and_nothing_is_created() -> None:
    chrome = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # type: ignore[arg-type]
    )

    assert resolved == ("gizmo-1", False)
    assert chrome.steps == ["lookup"]


def test_a_missing_project_is_created_and_read_back() -> None:
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ],
            "open_new": [{"ok": True}],
            "name_field": [{"ok": True, "value": "chatgpt-use"}],
            "confirm": [{"ok": True}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # type: ignore[arg-type]
    )

    assert resolved == ("gizmo-2", True)
    assert chrome.steps == ["lookup", "open_new", "name_field", "confirm", "lookup"]


def test_two_projects_with_one_name_are_ambiguous_and_not_a_project() -> None:
    chrome = FakeChrome({"lookup": [{"ok": False, "error": "ambiguous", "count": 2}]})

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # type: ignore[arg-type]
    )

    assert resolved is None
    assert "open_new" not in chrome.steps, "an ambiguous name must not create a project"


def test_a_creation_that_cannot_happen_is_a_failure() -> None:
    chrome = FakeChrome(
        {
            "lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}],
            "open_new": [{"ok": False, "error": "the page has no new-project control"}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # type: ignore[arg-type]
    )

    assert resolved is None


def test_a_list_that_has_not_rendered_creates_nothing() -> None:
    """The absence of the name is evidence only in a list that is there."""
    chrome = FakeChrome({"lookup": [{"ok": False, "error": "no project", "count": 0}]})

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.01)  # type: ignore[arg-type]
    )

    assert resolved is None
    assert "open_new" not in chrome.steps, "a list that never rendered proves nothing"


def test_the_lookup_waits_for_the_list_to_render() -> None:
    """A sidebar that renders late is waited for, not taken for an empty list."""
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ],
            "open_new": [{"ok": True}],
            "name_field": [{"ok": True, "value": "chatgpt-use"}],
            "confirm": [{"ok": True}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # type: ignore[arg-type]
    )

    assert resolved == ("gizmo-2", True)
    assert chrome.steps == [
        "lookup",
        "lookup",
        "open_new",
        "name_field",
        "confirm",
        "lookup",
    ]


def test_a_filing_counts_only_when_the_membership_can_be_seen() -> None:
    chrome = FakeChrome(
        {
            "menu": [{"ok": True}],
            "move": [{"ok": True}],
            "pick": [{"ok": True, "count": 1}],
            "member": [{"ok": True, "member": True}],
        }
    )

    filed = asyncio.run(
        ChromeUsePage(chrome).file_into_project(  # type: ignore[arg-type]
            "convo-1", "gizmo-1", "chatgpt-use", 5.0
        )
    )

    assert filed is True
    assert chrome.steps == ["menu", "move", "pick", "member"]


def test_a_membership_that_cannot_be_seen_is_not_a_filing() -> None:
    chrome = FakeChrome(
        {
            "menu": [{"ok": True}],
            "move": [{"ok": True}],
            "pick": [{"ok": True, "count": 1}],
            "member": [{"ok": True, "member": False}],
        }
    )

    filed = asyncio.run(
        ChromeUsePage(chrome).file_into_project(  # type: ignore[arg-type]
            "convo-1", "gizmo-1", "chatgpt-use", 0.01
        )
    )

    assert filed is False


class FakeProjectPage:
    """A page that knows about projects and nothing else."""

    def __init__(self, resolved: tuple[str, bool] | None) -> None:
        self.resolved = resolved
        self.opened: list[str] = []

    async def ensure_project(self, name: str, timeout: float) -> tuple[str, bool] | None:
        return self.resolved

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        return True

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        return True

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        self.opened.append(url)


def test_a_project_that_cannot_be_found_is_a_failure_and_not_a_plain_chat() -> None:
    page = FakeProjectPage(None)
    conversation = Conversation(page, project="chatgpt-use")  # type: ignore[arg-type]

    with pytest.raises(AppError) as raised:
        asyncio.run(
            enter_project(
                conversation,
                page,  # type: ignore[arg-type]
                "chatgpt-use",
                Deadline.in_seconds(5.0),
            )
        )

    assert "chatgpt-use" in raised.value.message
    assert page.opened == [], "the run must not go on in a chat without the project"


class TinyPage:
    """Just enough page for the filing that happens before the first turn."""

    def __init__(self, convo: str = "convo-1") -> None:
        self.convo = convo

    async def convo_id(self, timeout: float) -> str:
        return self.convo

    async def file_into_project(
        self, convo_id: str, gizmo_id: str, name: str, timeout: float
    ) -> bool:
        return False


def test_a_conversation_that_cannot_be_filed_never_sends_its_prompt() -> None:
    page = TinyPage()
    conversation = Conversation(page, project="chatgpt-use")  # type: ignore[arg-type]
    conversation.latch("convo-1")
    conversation.pending_project = "gizmo-1"

    with pytest.raises(AppError) as raised:
        asyncio.run(
            TurnRunner(page, conversation).run("the prompt", budget=10.0)  # type: ignore[arg-type]
        )

    assert raised.value.submitted is Submitted.no
    assert "chatgpt-use" in raised.value.message


def test_no_project_operation_talks_to_a_private_endpoint() -> None:
    """The conversation record is read; nothing else is touched.

    The record reader is the one script that asks for
    /backend-api/conversation/<id> -- it reads the reply, and it is not a
    project operation.
    """
    for path in sorted(path for directory in JS_DIRS for path in directory.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        assert "/backend-api/projects" not in text, path.name
        assert "/backend-api/gizmos" not in text, path.name
        if "/backend-api/conversation" in text:
            assert path.name == "server_final.js", path.name
