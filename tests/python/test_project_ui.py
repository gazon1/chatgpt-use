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
from chatgpt_use.domain.errors import AppError, Submitted
from chatgpt_use.domain.turn import Deadline

#: Where the page's own scripts live: the probes in `js/` and the two
#: UI flows' scripts in `ui/`.
JS_DIRS = [Path(page_module.__file__).parent / "js", Path(page_module.__file__).parent / "ui"]


class FakeChrome:
    """A page that answers the project steps from a script."""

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

    async def eval(self, js: str, *, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', js)
        assert found is not None, js
        step = found.group(1)
        self.steps.append(step)
        self.timeouts.append(timeout)
        delay = self.sleeps.get(step)
        if delay:
            await asyncio.sleep(delay)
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
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved == ("gizmo-1", False)
    assert chrome.steps == ["lookup", "cleanup"], "the operation gives its state back"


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
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved == ("gizmo-2", True)
    assert chrome.steps == ["lookup", "open_new", "name_field", "confirm", "lookup", "cleanup"]


def test_two_projects_with_one_name_are_ambiguous_and_not_a_project() -> None:
    chrome = FakeChrome({"lookup": [{"ok": False, "error": "ambiguous", "count": 2}]})

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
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
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved is None


def test_a_list_that_has_not_rendered_creates_nothing() -> None:
    """The absence of the name is evidence only in a list that is there."""
    chrome = FakeChrome({"lookup": [{"ok": False, "error": "no project", "count": 0}]})

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.01)  # ty: ignore[invalid-argument-type]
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
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved == ("gizmo-2", True)
    assert chrome.steps == [
        "lookup",
        "lookup",
        "open_new",
        "name_field",
        "confirm",
        "lookup",
        "cleanup",
    ]


def test_a_filing_counts_only_when_the_membership_can_be_seen() -> None:
    chrome = FakeChrome(
        {
            "menu": [{"ok": True}],
            "move": [{"ok": True}],
            "pick": [{"ok": True, "count": 1}],
            "member": [
                {"ok": True, "member": False, "state": "not_member"},
                {"ok": True, "member": True, "state": "member"},
            ],
        }
    )

    filed = asyncio.run(
        ChromeUsePage(chrome).file_into_project(  # ty: ignore[invalid-argument-type]
            "convo-1", "gizmo-1", "chatgpt-use", 5.0
        )
    )

    assert filed is True
    # The membership is read first: a read-back that cannot tell our move
    # from the state we found is no proof at all.
    assert chrome.steps == ["member", "menu", "move", "pick", "member", "cleanup"]


def test_a_step_that_touched_nothing_is_asked_again() -> None:
    """A `wait` answer means nothing was clicked, so asking again is safe."""
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ],
            "open_new": [
                {"ok": False, "error": "the dialog has not opened", "wait": True},
                {"ok": True},
            ],
            "name_field": [{"ok": True, "value": "chatgpt-use"}],
            "confirm": [{"ok": True}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved == ("gizmo-2", True)
    assert chrome.steps == [
        "lookup",
        "open_new",
        "open_new",
        "name_field",
        "confirm",
        "lookup",
        "cleanup",
    ]


def test_a_step_that_may_have_clicked_is_not_asked_again() -> None:
    """A step that fails outright may have clicked: a second click would do it twice."""
    chrome = FakeChrome(
        {
            "lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}],
            "open_new": [{"ok": False, "error": "the page has no new-project control"}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved is None
    assert chrome.steps == [
        "lookup",
        "open_new",
        "cleanup",
    ], "the failed step must not be tried again"


def test_a_created_project_is_waited_for_and_never_created_twice() -> None:
    """The create happens once; afterwards the name is waited for."""
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ],
            "open_new": [{"ok": True}],
            "name_field": [{"ok": True, "value": "chatgpt-use"}],
            "confirm": [{"ok": True}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved == ("gizmo-2", True)
    assert chrome.steps.count("open_new") == 1, "a project is created once"
    assert chrome.steps == [
        "lookup",
        "open_new",
        "name_field",
        "confirm",
        "lookup",
        "lookup",
        "cleanup",
    ]


def test_a_created_project_the_page_never_shows_is_not_a_project() -> None:
    """A project that cannot be seen is not one this run can vouch for."""
    chrome = FakeChrome(
        {
            "lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}],
            "open_new": [{"ok": True}],
            "name_field": [{"ok": True, "value": "chatgpt-use"}],
            "confirm": [{"ok": True}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.05)  # ty: ignore[invalid-argument-type]
    )

    assert resolved is None
    assert chrome.steps.count("open_new") == 1, "the create is not repeated"


def test_a_membership_the_page_cannot_say_moves_nothing() -> None:
    """An unknown membership is not a "not in the project".

    The page has not shown where the conversation lives. It may be in the
    project already, so nothing is moved: a move on that ground would
    change something the run cannot vouch for.
    """
    chrome = FakeChrome(
        {
            "menu": [{"ok": True}],
            "move": [{"ok": True}],
            "pick": [{"ok": True, "count": 1}],
            "member": [{"ok": True, "member": False, "state": "unknown"}],
        }
    )

    filed = asyncio.run(
        ChromeUsePage(chrome).file_into_project(  # ty: ignore[invalid-argument-type]
            "convo-1", "gizmo-1", "chatgpt-use", 5.0
        )
    )

    assert filed is False
    assert "menu" not in chrome.steps, "the conversation was moved on an unknown membership"


def test_a_membership_that_cannot_be_seen_is_not_a_filing() -> None:
    chrome = FakeChrome(
        {
            "menu": [{"ok": True}],
            "move": [{"ok": True}],
            "pick": [{"ok": True, "count": 1}],
            "member": [{"ok": True, "member": False, "state": "not_member"}],
        }
    )

    filed = asyncio.run(
        ChromeUsePage(chrome).file_into_project(  # ty: ignore[invalid-argument-type]
            "convo-1", "gizmo-1", "chatgpt-use", 0.05
        )
    )

    assert filed is False


def test_a_conversation_already_in_the_project_is_not_moved_again() -> None:
    """It is filed already, so there is nothing to move -- and a move would
    make the read-back prove nothing."""
    chrome = FakeChrome({"member": [{"ok": True, "member": True, "state": "member"}]})

    filed = asyncio.run(
        ChromeUsePage(chrome).file_into_project(  # ty: ignore[invalid-argument-type]
            "convo-1", "gizmo-1", "chatgpt-use", 5.0
        )
    )

    assert filed is True
    assert chrome.steps == ["member", "cleanup"], "the conversation was moved again"


def test_a_name_the_page_rewrote_is_not_a_project() -> None:
    """The page holds another name: the create control is not pressed."""
    chrome = FakeChrome(
        {
            "lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}],
            "open_new": [{"ok": True}],
            "name_field": [{"ok": True, "value": "chatgpt-use DEV"}],
        }
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved is None
    assert "confirm" not in chrome.steps, "the create control was pressed with another name"


# -- the deadline is absolute -----------------------------------------------


def test_a_deadline_that_is_gone_stops_the_create() -> None:
    """The new-project control is not clicked once the budget is spent."""
    chrome = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.0)  # ty: ignore[invalid-argument-type]
    )

    assert resolved is None
    assert "open_new" not in chrome.steps, "the create control was clicked after the deadline"


def test_a_deadline_that_is_gone_stops_the_dialog() -> None:
    """The dialog's own create control is not clicked once the budget is spent."""
    chrome = FakeChrome(
        {
            "lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}],
            "open_new": [{"ok": True}],
            "name_field": [{"ok": True, "value": "chatgpt-use"}],
            "confirm": [{"ok": True}],
        },
        sleeps={"name_field": 0.1},
    )

    resolved = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.05)  # ty: ignore[invalid-argument-type]
    )

    assert resolved is None
    assert "confirm" not in chrome.steps, "the create control was clicked after the deadline"


def test_a_step_is_never_given_more_than_what_is_left() -> None:
    """The browser gets the rest of the budget, not a floor of its own."""
    chrome = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})

    asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.2)  # ty: ignore[invalid-argument-type]
    )

    assert chrome.timeouts
    assert max(chrome.timeouts) <= 0.2, f"a step was given a budget of its own: {chrome.timeouts}"


class FakeProjectPage:
    """A page that knows about projects and nothing else.

    The "loads" flag says whether the project's own page comes up: a
    project that resolves but whose page never loads is a project the
    conversation cannot be born in.
    """

    def __init__(self, resolved: tuple[str, bool] | None, *, loads: bool = True) -> None:
        self.resolved = resolved
        self.loads = loads
        self.opened: list[str] = []

    async def ensure_project(self, name: str, timeout: float) -> tuple[str, bool] | None:
        return self.resolved

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        return self.loads

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        return self.loads

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        self.opened.append(url)


def test_a_project_that_cannot_be_found_is_a_failure_and_not_a_plain_chat() -> None:
    page = FakeProjectPage(None)
    conversation = Conversation(page, project="chatgpt-use")  # ty: ignore[invalid-argument-type]

    with pytest.raises(AppError) as raised:
        asyncio.run(
            enter_project(
                conversation,
                page,  # ty: ignore[invalid-argument-type]
                "chatgpt-use",
                Deadline.in_seconds(5.0),
            )
        )

    assert "chatgpt-use" in raised.value.message
    assert page.opened == [], "the run must not go on in a chat without the project"


def test_a_project_page_that_does_not_load_stops_the_run_before_the_prompt() -> None:
    """The conversation must be born inside the project, so nothing is sent.

    There is no plain-chat fallback: a chat outside the project would
    answer a different question than the one that was asked.
    """
    page = FakeProjectPage(("gizmo-1", False), loads=False)
    conversation = Conversation(page, project="chatgpt-use")  # ty: ignore[invalid-argument-type]

    with pytest.raises(AppError) as raised:
        asyncio.run(
            enter_project(
                conversation,
                page,  # ty: ignore[invalid-argument-type]
                "chatgpt-use",
                Deadline.in_seconds(0.01),
            )
        )

    assert raised.value.submitted is Submitted.no
    assert "nothing was sent" in raised.value.message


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
