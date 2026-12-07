"""The Project operations, through the page's own controls (issue #70).

The DOM fixtures live in scripts/dom-fixtures.mjs; what is tested here is
the flow around them: the lookup that must not pick a similar name, the
creation that must reuse an existing project, the creation nobody saw, and
the failures that must happen before the prompt is sent.
"""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.browser import page as page_module
from chatgpt_use.adapters.browser import scripts as scripts_module
from chatgpt_use.adapters.browser.conversation import Conversation, enter_project
from chatgpt_use.adapters.browser.page import ChromeUsePage
from chatgpt_use.adapters.browser.project_ui import Creation, Membership, ProjectOutcome
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import ProjectStateError
from chatgpt_use.domain.turn import Deadline
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.projects import ProjectNote, ProjectState

#: Where the page's own scripts live: the probes in `js/` and the two
#: UI flows' scripts in `ui/`.
JS_DIRS = [Path(page_module.__file__).parent / "js", Path(page_module.__file__).parent / "ui"]

#: The selector of a target, with the operation's id in it. The id is
#: random, so the answers write a placeholder and the page fills in the id
#: of the operation the call belonged to.
TARGET = '[data-cgu-target="a{op}-1"]'


def proof(selector: str, **overrides: Any) -> dict[str, Any]:
    """The proof of the control a step chose."""
    found = {
        "found": True,
        "unique": True,
        "visible": True,
        "owner": "the project list",
        "why": "the only one",
        "selector": selector,
    }
    found.update(overrides)
    return found


def _with_op(answer: Any, op_id: str) -> Any:
    """Put the operation's id into the selectors the answer names."""
    if isinstance(answer, dict):
        return {key: _with_op(value, op_id) for key, value in answer.items()}
    if isinstance(answer, list):
        return [_with_op(value, op_id) for value in answer]
    if isinstance(answer, str):
        return answer.replace("{op}", op_id)
    return answer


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
        #: The controls the browser was asked to press, in order.
        self.clicks: list[str] = []

    async def eval(self, js: str, *, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', js)
        assert found is not None, js
        step = found.group(1)
        op = re.search(r'op: "([a-z0-9]*)"', js)
        assert op is not None, js
        self.steps.append(step)
        self.timeouts.append(timeout)
        delay = self.sleeps.get(step)
        if delay:
            await asyncio.sleep(delay)
        queue = self.answers.get(step)
        if not queue:
            return {"ok": False, "error": f"no answer for {step}"}
        return _with_op(queue.pop(0) if len(queue) > 1 else queue[0], op.group(1))

    async def click(self, selector: str, timeout: float) -> None:
        """The browser pressing a control the page proved."""
        self.clicks.append(selector)


class RaisingChrome(FakeChrome):
    """A page that stops answering at one step.

    The page is asked again and again; the N-th time a step is asked, the
    page does not answer at all. That is what a page that cannot be
    reached looks like from here.
    """

    def __init__(
        self,
        answers: dict[str, list[dict[str, Any]]],
        *,
        step: str,
        nth: int = 1,
    ) -> None:
        super().__init__(answers)
        self._step_name = step
        self._nth = nth
        self._seen = 0

    async def eval(self, js: str, *, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', js)
        assert found is not None, js
        if found.group(1) == self._step_name:
            self._seen += 1
            if self._seen == self._nth:
                raise AppError(ErrorKind.error, "the page did not answer")
        return await super().eval(js, timeout=timeout)


class CancelChrome(FakeChrome):
    """A page that is stopped at one step.

    The run is cancelled the N-th time a step is asked: the step never
    answers, because the run that asked it is gone. A cancellation is not
    an Exception, and a run that stopped before it pressed anything must
    not leave the claim of a name behind.

    The click can be stopped as well. That is the one place where the
    create control may have been pressed, and the claim has to stay.
    """

    def __init__(
        self,
        answers: dict[str, list[dict[str, Any]]],
        *,
        step: str | None = None,
        nth: int = 1,
        cancel_click: bool = False,
    ) -> None:
        super().__init__(answers)
        self._step_name = step
        self._nth = nth
        self._seen = 0
        self._cancel_click = cancel_click

    async def eval(self, js: str, *, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', js)
        assert found is not None, js
        if self._step_name is not None and found.group(1) == self._step_name:
            self._seen += 1
            if self._seen == self._nth:
                raise asyncio.CancelledError()
        return await super().eval(js, timeout=timeout)

    async def click(self, selector: str, timeout: float) -> None:
        if self._cancel_click:
            # The control was handed to the browser: it may have been
            # pressed, and the run that stopped does not know.
            self.clicks.append(selector)
            raise asyncio.CancelledError()
        await super().click(selector, timeout)


class FatalChrome(FakeChrome):
    """A browser that fails in a way that has a kind.

    A browser that was stopped, or that never answered, says nothing
    about the page. The flow has to say THAT, and not turn it into a soft
    answer: "the project is not there" and "the membership is unknown"
    are facts the run did not learn.
    """

    def __init__(
        self,
        answers: dict[str, list[dict[str, Any]]],
        *,
        step: str | None = None,
        nth: int = 1,
        kind: ErrorKind = ErrorKind.cancelled,
        fail_click: bool = False,
    ) -> None:
        super().__init__(answers)
        self._step_name = step
        self._nth = nth
        self._kind = kind
        self._fail_click = fail_click
        self._seen = 0

    async def eval(self, js: str, *, timeout: float) -> Any:
        found = re.search(r'step: "([a-z_]+)"', js)
        assert found is not None, js
        if self._step_name is not None and found.group(1) == self._step_name:
            self._seen += 1
            if self._seen == self._nth:
                raise AppError(self._kind, "the browser was stopped")
        return await super().eval(js, timeout=timeout)

    async def click(self, selector: str, timeout: float) -> None:
        if self._fail_click:
            # The control was handed to the browser: it may have been
            # pressed, and the run that was stopped does not know.
            self.clicks.append(selector)
            raise AppError(self._kind, "the browser was stopped")
        await super().click(selector, timeout)


def _create_answers(**extra: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """The answers of a creation that goes through.

    The create control is handed to the browser the way the page hands it
    over: with the proof of what it is. The browser presses it, and the
    step is asked again -- and then the page says it is done.
    """
    answers: dict[str, list[dict[str, Any]]] = {
        "open_new": [{"ok": True}],
        "name_field": [{"ok": True, "value": "chatgpt-use"}],
        "confirm": [
            {
                "ok": False,
                "act": {"selector": TARGET, "action": "click"},
                "evidence": proof(TARGET),
            },
            {"ok": True},
        ],
    }
    answers.update(extra)
    return answers


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flow waits for the page; the tests do not."""
    monkeypatch.setattr(scripts_module, "STEP_WAIT", 0.0)


@pytest.fixture()
def paths(tmp_path: Path) -> Paths:
    """Where the claims of the projects live: a file the next run reads."""
    return Paths(home=tmp_path)


def test_an_existing_project_is_reused_and_nothing_is_created() -> None:
    chrome = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == "gizmo-1"
    assert outcome.creation is Creation.NOT_CREATED
    assert chrome.steps == ["lookup", "cleanup"], "the operation gives its state back"


def test_a_missing_project_is_created_and_read_back() -> None:
    chrome = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.CREATED
    assert chrome.steps == [
        "lookup",
        "lookup",
        "open_new",
        "name_field",
        "confirm",
        "confirm",
        "lookup",
        "cleanup",
    ]
    assert len(chrome.clicks) == 1, "the create control was pressed once"


def test_two_projects_with_one_name_are_ambiguous_and_not_a_project() -> None:
    chrome = FakeChrome({"lookup": [{"ok": False, "error": "ambiguous", "count": 2}]})

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == ""
    assert outcome.creation is Creation.NOT_CREATED
    assert "open_new" not in chrome.steps, "an ambiguous name must not create a project"


def test_a_creation_that_cannot_happen_is_a_failure() -> None:
    chrome = FakeChrome(
        {
            "lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}],
            "open_new": [{"ok": False, "error": "the page has no new-project control"}],
        }
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == ""
    assert outcome.creation is Creation.NOT_CREATED
    assert chrome.clicks == [], "nothing was pressed"


def test_a_list_that_has_not_rendered_creates_nothing() -> None:
    """The absence of the name is evidence only in a list that is there."""
    chrome = FakeChrome({"lookup": [{"ok": False, "error": "no project", "count": 0}]})

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.01)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.creation is Creation.UNKNOWN
    assert "open_new" not in chrome.steps, "a list that never rendered proves nothing"


def test_the_lookup_waits_for_the_list_to_render() -> None:
    """A sidebar that renders late is waited for, not taken for an empty list."""
    chrome = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.CREATED
    assert chrome.steps == [
        "lookup",
        "lookup",
        "lookup",
        "open_new",
        "name_field",
        "confirm",
        "confirm",
        "lookup",
        "cleanup",
    ]


def test_a_step_that_touched_nothing_is_asked_again() -> None:
    """A `wait` answer means nothing was clicked, so asking again is safe."""
    chrome = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ],
            open_new=[
                {"ok": False, "error": "the dialog has not opened", "wait": True},
                {"ok": True},
            ],
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.CREATED
    assert chrome.steps == [
        "lookup",
        "lookup",
        "open_new",
        "open_new",
        "name_field",
        "confirm",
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

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == ""
    assert chrome.steps == [
        "lookup",
        "lookup",
        "open_new",
        "cleanup",
    ], "the failed step must not be tried again"


def test_a_created_project_is_waited_for_and_never_created_twice() -> None:
    """The create happens once; afterwards the name is waited for."""
    chrome = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 5.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == "gizmo-2"
    assert chrome.steps.count("open_new") == 1, "a project is created once"
    assert chrome.steps == [
        "lookup",
        "lookup",
        "open_new",
        "name_field",
        "confirm",
        "confirm",
        "lookup",
        "lookup",
        "cleanup",
    ]


def test_a_created_project_the_page_never_shows_is_not_a_project() -> None:
    """A project that cannot be seen is not one this run can vouch for.

    The create control was pressed, so the project MAY be there: the run
    says so, and it does not say that it is not.
    """
    chrome = FakeChrome(
        _create_answers(
            lookup=[{"ok": False, "error": "no project", "count": 0, "ready": True}],
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.5)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == ""
    assert outcome.creation is Creation.UNKNOWN
    assert chrome.steps.count("open_new") == 1, "the create is not repeated"


def test_a_run_after_an_unconfirmed_creation_does_not_create_a_second_project() -> None:
    """A creation nobody saw is not created again by the next run.

    The first run pressed the create control and the page never showed the
    project. The next run reconciles that: it looks the name up, and if the
    list does not hold it, it says that it cannot tell -- instead of
    pressing Create a second time and leaving two projects with one name.
    """
    projects = ProjectState()
    first = FakeChrome(
        _create_answers(
            lookup=[{"ok": False, "error": "no project", "count": 0, "ready": True}],
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(first, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 0.5
        )
    )

    assert outcome.creation is Creation.UNKNOWN
    assert first.clicks, "the create control was pressed"

    second = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )

    again = asyncio.run(
        ChromeUsePage(second, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.UNKNOWN
    assert "a run of" in again.detail, again.detail
    assert second.clicks == [], "a second project with the same name was created"
    assert "open_new" not in second.steps, "the create control was pressed again"


def test_a_project_that_shows_up_later_settles_the_pending_creation() -> None:
    """The claim becomes the confirmed creation once the page shows it.

    The claim goes -- it was settled -- and the creation comes: the name
    stays taken, and the id of the project is written down, so a run whose
    list is behind does not make a second project of that name.
    """
    projects = ProjectState()
    projects.claim("chatgpt-use")

    chrome = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-2", "count": 1}]})

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.NOT_CREATED
    assert projects.pending("chatgpt-use") is None, "the note was not settled"
    made = projects.created("chatgpt-use")
    assert made is not None, "the creation was not written down"
    assert made.project_id == "gizmo-2", made.project_id


def test_a_created_project_keeps_its_name_taken() -> None:
    """A creation the page showed is settled: the claim goes, the name stays.

    The claim was taken before the create control was pressed, so it has
    to be settled when the page shows the project -- otherwise the next
    run would find a claim of a project that is already there. The name
    stays taken by the confirmed creation: the list of another tab may
    still show what it showed before the creation.
    """
    projects = ProjectState()
    chrome = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.CREATED
    assert projects.pending("chatgpt-use") is None, "the claim was not given back"
    assert projects.created("chatgpt-use") is not None, "the name was not kept"


def test_two_runs_do_not_both_press_the_create_control(paths: Paths) -> None:
    """Two runs that want one name: the create control is pressed once.

    The right to create the name is taken under the lock, before the
    control is handed to the browser, so the second run is told that
    somebody else holds it -- and it does not even open the dialog.
    """
    first = ProjectState(paths)
    second = ProjectState(paths)

    one = FakeChrome(
        _create_answers(
            lookup=[{"ok": False, "error": "no project", "count": 0, "ready": True}],
        )
    )
    outcome = asyncio.run(
        ChromeUsePage(one, first).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 0.5
        )
    )
    assert outcome.creation is Creation.UNKNOWN, "the first run pressed the control"
    assert one.clicks, "the create control was never pressed"

    two = FakeChrome({"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]})
    again = asyncio.run(
        ChromeUsePage(two, second).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.UNKNOWN
    assert two.clicks == [], "a second project with the same name was created"
    assert "open_new" not in two.steps, "the dialog was opened by a run that holds no right"


def test_a_run_that_cannot_take_the_right_does_not_open_the_dialog(paths: Paths) -> None:
    """A state that cannot be trusted stops the run before the dialog.

    A claim that cannot be read is not a claim that says nobody else is
    creating the project: the run says it cannot tell, and presses
    nothing.
    """
    paths.projects_file.parent.mkdir(parents=True, exist_ok=True)
    paths.projects_file.write_text('{"pending": {"chatgpt-use": null}}', encoding="utf-8")
    projects = ProjectState(paths)
    chrome = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.UNKNOWN
    assert "open_new" not in chrome.steps, "the dialog was opened on a state that cannot be read"


def test_a_run_whose_list_catches_up_finds_the_project_the_other_run_created(paths: Paths) -> None:
    """A creation the page confirmed is a project that exists.

    The list of this tab does not show the project yet, but the notes do:
    a run created it and the page showed it. The list is asked again --
    and when it shows the project, that is the project. The note of the
    creation stays: one tab that shows the project does not prove that
    another tab's list has caught up.
    """
    projects = ProjectState(paths)
    projects.confirm("chatgpt-use", "gizmo-2")
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        }
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.NOT_CREATED
    assert chrome.clicks == [], "a project that is already there was created again"
    assert projects.created("chatgpt-use") is not None, "the note of the creation was forgotten"


def test_a_run_that_sees_the_project_settles_the_claim_of_another_run(paths: Paths) -> None:
    """The page settles the name for everybody.

    The first run holds the claim and has not written anything down yet.
    The second run's list shows the project -- the create control was
    pressed and the page showed the result -- so the claim becomes the
    confirmed creation. A third run may not take the right to create a
    second project of that name.
    """
    first = ProjectState(paths)
    assert first.claim("chatgpt-use") is not None

    seeing = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-2", "count": 1}]})

    outcome = asyncio.run(
        ChromeUsePage(seeing, ProjectState(paths)).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.NOT_CREATED

    note = ProjectState(paths).lookup_state("chatgpt-use")
    assert note.pending is None, "the claim of the other run was not settled"
    assert note.created is not None, "the creation was not written down"
    assert note.created.project_id == "gizmo-2", note.created.project_id
    assert ProjectState(paths).claim("chatgpt-use") is None, (
        "a third run may create a second project of that name"
    )


def test_a_run_whose_list_is_behind_does_not_create_a_second_project(paths: Paths) -> None:
    """The creation that another run confirmed holds the name.

    One run's list shows the project, and the note of the creation stays:
    one tab that shows the project does not prove that another tab's list
    has caught up. The run whose list is behind does not create a second
    project of that name -- it says that it cannot tell.
    """
    projects = ProjectState(paths)
    projects.confirm("chatgpt-use", "gizmo-2")

    seeing = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-2", "count": 1}]})
    asyncio.run(
        ChromeUsePage(seeing, ProjectState(paths)).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )
    assert ProjectState(paths).created("chatgpt-use") is not None, (
        "the note was dropped by a run that saw the project"
    )

    behind = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )

    again = asyncio.run(
        ChromeUsePage(behind, ProjectState(paths)).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.UNKNOWN, again.detail
    assert behind.clicks == [], "a second project with the same name was created"
    assert "open_new" not in behind.steps, "the create control was pressed again"


def test_the_claim_is_given_back_when_the_list_does_not_render_after_it(paths: Paths) -> None:
    """Nothing was pressed, so the right goes back.

    The list is read again after the claim was taken, and this time it
    cannot say what it holds. The create control was never pressed, so no
    project can have been made -- and the claim of a name that nobody
    created anything of is a name that stays blocked for nothing.
    """
    projects = ProjectState(paths)
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "the list is not there", "count": 0},
            ]
        }
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.UNKNOWN
    assert "open_new" not in chrome.steps, "the create control was pressed"
    assert projects.pending("chatgpt-use") is None, "the claim was not given back"


def test_the_claim_is_given_back_when_the_second_read_of_the_list_fails(paths: Paths) -> None:
    """The page that cannot answer the second read leaves no claim behind.

    The claim was taken, the page stopped answering, and the run ended.
    Nothing was pressed, so the right goes back: the next run may take it
    again and create the project.
    """
    projects = ProjectState(paths)
    chrome = RaisingChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
        step="lookup",
        nth=2,
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.UNKNOWN
    assert "open_new" not in chrome.steps, "the create control was pressed"
    assert projects.pending("chatgpt-use") is None, "the claim was not given back"


@pytest.mark.parametrize("broken", ["not rendered", "no answer"])
def test_the_next_run_may_create_the_project_after_a_failed_second_read(
    paths: Paths, broken: str
) -> None:
    """The name is not blocked by a run that never pressed anything.

    The first run took the right and gave it back -- it never pressed the
    create control. The second run may take it again and create the
    project, and it does.
    """
    projects = ProjectState(paths)
    if broken == "not rendered":
        first = FakeChrome(
            {
                "lookup": [
                    {"ok": False, "error": "no project", "count": 0, "ready": True},
                    {"ok": False, "error": "the list is not there", "count": 0},
                ]
            }
        )
    else:
        first = RaisingChrome(
            {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
            step="lookup",
            nth=2,
        )

    outcome = asyncio.run(
        ChromeUsePage(first, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )
    assert outcome.creation is Creation.UNKNOWN

    second = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )

    again = asyncio.run(
        ChromeUsePage(second, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.CREATED, again.detail
    assert second.clicks, "the create control was never pressed"


def test_a_failure_while_the_create_control_is_pressed_keeps_the_claim(paths: Paths) -> None:
    """The one place where a project may exist without anybody seeing it.

    The browser pressed the create control and the page stopped answering
    right after. The project may be there -- so the claim stays, and the
    next run reconciles it instead of creating a second project of that
    name.
    """
    projects = ProjectState(paths)
    chrome = RaisingChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
            ]
        ),
        step="confirm",
        nth=2,
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.UNKNOWN
    assert chrome.clicks, "the create control was never pressed"
    assert projects.pending("chatgpt-use") is not None, "the claim was given back"

    next_run = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )
    again = asyncio.run(
        ChromeUsePage(next_run, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.UNKNOWN, again.detail
    assert next_run.clicks == [], "a second project with the same name was created"
    assert "open_new" not in next_run.steps, "the create control was pressed again"


def test_a_cancellation_while_the_list_is_read_again_gives_the_claim_back(paths: Paths) -> None:
    """A run that was stopped before it pressed anything leaves no claim.

    The right was taken, the list was asked again, and the run was stopped
    there. A cancellation is not an Exception, and a claim that a stopped
    run left behind is a name that nobody may ever create again. The right
    goes back, and the run that was stopped keeps saying it was stopped:
    a cancellation is not an outcome of the flow.
    """
    projects = ProjectState(paths)
    chrome = CancelChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
        step="lookup",
        nth=2,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert projects.pending("chatgpt-use") is None, "the claim was left behind"
    assert "open_new" not in chrome.steps, "the create control was pressed"


@pytest.mark.parametrize("step", ["open_new", "name_field"])
def test_a_cancellation_before_the_create_control_gives_the_claim_back(
    paths: Paths, step: str
) -> None:
    """The dialog and the name are not the create control.

    The run was stopped while the dialog was opening, or while the name
    was being written. Neither of them can have made a project, so the
    right goes back and the next run may take it again.
    """
    projects = ProjectState(paths)
    chrome = CancelChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
            ]
        ),
        step=step,
        nth=1,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert projects.pending("chatgpt-use") is None, "the claim was left behind"
    assert chrome.clicks == [], "the create control was pressed"

    # The next run may take the right again, and it does.
    second = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )
    outcome = asyncio.run(
        ChromeUsePage(second, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.CREATED
    assert outcome.id == "gizmo-2"


def test_the_next_run_may_create_the_project_after_a_cancellation(paths: Paths) -> None:
    """A name that nobody created anything of is not blocked.

    The first run took the right and was stopped before it pressed
    anything, so it gave the right back. The second run takes it again and
    creates the project.
    """
    projects = ProjectState(paths)
    stopped = CancelChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
        step="lookup",
        nth=2,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            ChromeUsePage(stopped, projects).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    second = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )
    outcome = asyncio.run(
        ChromeUsePage(second, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.CREATED
    assert outcome.id == "gizmo-2"


def test_a_cancellation_while_the_create_control_is_pressed_keeps_the_claim(
    paths: Paths,
) -> None:
    """The one place where a project may exist without anybody seeing it.

    The create control was handed to the browser and the run was stopped
    there: the control may have been pressed. The claim stays, and the next
    run reconciles the name instead of creating a second project of it.
    """
    projects = ProjectState(paths)
    chrome = CancelChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
            ]
        ),
        cancel_click=True,
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert chrome.clicks, "the create control was never pressed"
    assert projects.pending("chatgpt-use") is not None, "the claim was given back"

    next_run = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )
    again = asyncio.run(
        ChromeUsePage(next_run, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.UNKNOWN, again.detail
    assert next_run.clicks == [], "a second project with the same name was created"
    assert "open_new" not in next_run.steps, "the create control was pressed again"


def test_a_run_that_cannot_take_the_right_asks_the_list_again() -> None:
    """The right was taken in between: the list is read again.

    The first read of the list said that the project is not there, and
    somebody else took the right to create it in between. The list is
    read again -- the world moves -- and if it shows the project now,
    that is the project.
    """

    class TakenState(ProjectState):
        """A state whose right is held by somebody else."""

        def lookup_state(self, name: str) -> ProjectNote:
            return ProjectNote()

        def claim(self, name: str, at: float | None = None) -> str | None:
            return None

    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        }
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, TakenState()).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.id == "gizmo-2"
    assert outcome.creation is Creation.NOT_CREATED
    assert chrome.clicks == [], "the create control was pressed without the right to press it"


class _Overlapping:
    """A run that goes on in a thread, so two runs can overlap.

    The runs of this test have to meet: one of them reads the notes
    while the other one is creating the project. A thread is what lets
    them be in the same place at the same time.
    """

    def __init__(self, what: Any) -> None:
        self._what = what
        self._answered: dict[str, Any] = {}
        self._thread = threading.Thread(target=self._target)
        self._thread.start()

    def _target(self) -> None:
        self._answered["value"] = self._what()

    def join(self) -> Any:
        """Wait for the run, and hand back what it answered."""
        self._thread.join(timeout=30)
        assert not self._thread.is_alive(), "the run did not finish"
        return self._answered.get("value")


def _late_run(paths: Paths, read: threading.Event, created: threading.Event) -> ProjectState:
    """The state of a run that was late.

    It read the notes BEFORE the other run created the project, and it
    takes the right afterwards: that is the interleaving that makes a
    duplicate possible, and it is made on purpose here.
    """

    class LateState(ProjectState):
        def lookup_state(self, name: str) -> ProjectNote:
            read.set()
            return super().lookup_state(name)

        def claim(self, name: str, at: float | None = None) -> str | None:
            assert created.wait(timeout=30), "the other run did not create the project"
            return super().claim(name, at)

    return LateState(paths)


def test_a_run_that_read_the_list_before_the_project_was_created_does_not_create_it(
    paths: Paths,
) -> None:
    """The list of one run may be behind the world; the notes are not.

    The second run read the list BEFORE the first run created the
    project, so its own list still says that the project is not there.
    It reads the notes again, finds that the project was created, and
    does not press the create control: a second project with the same
    name is not a smaller mistake than an unknown one.
    """
    read = threading.Event()
    created = threading.Event()

    class EarlyChrome(FakeChrome):
        """The page of the run that creates the project.

        Its first read of the list waits for the other run's read of the
        notes: the other run's list is then certainly the one it was
        before the creation.
        """

        async def eval(self, js: str, *, timeout: float) -> Any:
            if 'step: "lookup"' in js:
                assert read.wait(timeout=30), "the other run did not read the notes"
            return await super().eval(js, timeout=timeout)

    early = EarlyChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )
    late = FakeChrome({"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]})

    def create_it() -> ProjectOutcome:
        outcome = asyncio.run(
            ChromeUsePage(early, ProjectState(paths)).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )
        created.set()
        return outcome

    def look_it_up() -> ProjectOutcome:
        return asyncio.run(
            ChromeUsePage(late, _late_run(paths, read, created)).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    late_run = _Overlapping(look_it_up)
    made = create_it()
    again = late_run.join()

    assert made.creation is Creation.CREATED, made.detail
    assert early.clicks, "the create control was never pressed"
    assert again.creation is Creation.UNKNOWN, again.detail
    assert "created" in again.detail, again.detail
    assert late.clicks == [], "a second project with the same name was created"
    assert "open_new" not in late.steps, "the create control was pressed again"


def test_three_runs_of_one_name_create_one_project(paths: Paths) -> None:
    """Three runs that want one name: the create control is pressed once.

    The two late runs both read the list before the project was created,
    and both read the notes before it was: neither of them may press the
    create control.
    """
    read = threading.Event()
    created = threading.Event()

    class EarlyChrome(FakeChrome):
        async def eval(self, js: str, *, timeout: float) -> Any:
            if 'step: "lookup"' in js:
                assert read.wait(timeout=30), "the other run did not read the notes"
            return await super().eval(js, timeout=timeout)

    early = EarlyChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )
    behind = [
        FakeChrome({"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]})
        for _ in range(2)
    ]

    def create_it() -> ProjectOutcome:
        outcome = asyncio.run(
            ChromeUsePage(early, ProjectState(paths)).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )
        created.set()
        return outcome

    def look_it_up(late: FakeChrome) -> ProjectOutcome:
        return asyncio.run(
            ChromeUsePage(late, _late_run(paths, read, created)).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    late_runs = [_Overlapping(lambda late=late: look_it_up(late)) for late in behind]
    made = create_it()
    again = [run.join() for run in late_runs]

    assert made.creation is Creation.CREATED, made.detail
    assert len(early.clicks) == 1, "the create control was pressed more than once"
    for outcome in again:
        assert outcome.creation is Creation.UNKNOWN, outcome.detail
    for late in behind:
        assert late.clicks == [], "a second project with the same name was created"
        assert "open_new" not in late.steps, "the create control was pressed again"


def test_a_membership_the_page_cannot_say_is_an_unknown() -> None:
    """An unknown membership is not a "not in the project".

    The page has not shown where the conversation lives. It may be in the
    project already, so nothing is moved: a move on that ground would
    change something the run cannot vouch for.
    """
    chrome = FakeChrome(
        {
            "lookup": [{"ok": True, "id": "gizmo-1", "count": 1}],
            "member": [{"ok": True, "member": False, "state": "unknown"}],
        }
    )

    state = asyncio.run(
        ChromeUsePage(chrome).verify_membership(  # ty: ignore[invalid-argument-type]
            "convo-1", "chatgpt-use", 0.05
        )
    )

    assert state is Membership.UNKNOWN
    assert chrome.steps[:3] == ["lookup", "cleanup", "member"]


def test_a_conversation_in_the_project_is_a_member() -> None:
    chrome = FakeChrome(
        {
            "lookup": [{"ok": True, "id": "gizmo-1", "count": 1}],
            "member": [{"ok": True, "member": True, "state": "member"}],
        }
    )

    state = asyncio.run(
        ChromeUsePage(chrome).verify_membership(  # ty: ignore[invalid-argument-type]
            "convo-1", "chatgpt-use", 5.0
        )
    )

    assert state is Membership.MEMBER


def test_a_conversation_in_another_project_is_not_a_member() -> None:
    chrome = FakeChrome(
        {
            "lookup": [{"ok": True, "id": "gizmo-1", "count": 1}],
            "member": [{"ok": True, "member": False, "state": "not_member"}],
        }
    )

    state = asyncio.run(
        ChromeUsePage(chrome).verify_membership(  # ty: ignore[invalid-argument-type]
            "convo-1", "chatgpt-use", 5.0
        )
    )

    assert state is Membership.NOT_MEMBER


def test_a_membership_that_contradicts_itself_is_an_unknown() -> None:
    """An answer that says two things at once says nothing.

    The page says the conversation is not in the project and says at the
    same time that it is in the project. The Python side is the boundary
    of the trust in the page's answer, so a contradiction there is an
    unknown -- not a choice between the two.
    """
    chrome = FakeChrome(
        {
            "lookup": [{"ok": True, "id": "gizmo-1", "count": 1}],
            "member": [{"ok": True, "member": True, "state": "not_member"}],
        }
    )

    state = asyncio.run(
        ChromeUsePage(chrome).verify_membership(  # ty: ignore[invalid-argument-type]
            "convo-1", "chatgpt-use", 0.05
        )
    )

    assert state is Membership.UNKNOWN


def test_a_membership_that_says_member_and_not_is_an_unknown() -> None:
    """The other way round is a contradiction as well."""
    chrome = FakeChrome(
        {
            "lookup": [{"ok": True, "id": "gizmo-1", "count": 1}],
            "member": [{"ok": True, "member": False, "state": "member"}],
        }
    )

    state = asyncio.run(
        ChromeUsePage(chrome).verify_membership(  # ty: ignore[invalid-argument-type]
            "convo-1", "chatgpt-use", 0.05
        )
    )

    assert state is Membership.UNKNOWN


def test_a_project_that_cannot_be_found_makes_the_membership_unknown() -> None:
    """Without the project there is nothing to compare the page with."""
    chrome = FakeChrome({"lookup": [{"ok": False, "error": "no project", "count": 0}]})

    state = asyncio.run(
        ChromeUsePage(chrome).verify_membership(  # ty: ignore[invalid-argument-type]
            "convo-1", "chatgpt-use", 5.0
        )
    )

    assert state is Membership.UNKNOWN
    assert "member" not in chrome.steps


# -- the deadline is absolute -----------------------------------------------


def test_a_deadline_that_is_gone_stops_the_create() -> None:
    """The new-project control is not clicked once the budget is spent."""
    chrome = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.0)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == ""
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

    outcome = asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.05)  # ty: ignore[invalid-argument-type]
    )

    assert outcome.id == ""
    assert "confirm" not in chrome.steps, "the create control was clicked after the deadline"


def test_a_step_is_never_given_more_than_what_is_left() -> None:
    """The browser gets the rest of the budget, not a floor of its own.

    The cleanup is the one exception: it is not work, it is giving back
    what the operation left on the page, and it has a budget of its own.
    """
    chrome = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})

    asyncio.run(
        ChromeUsePage(chrome).ensure_project("chatgpt-use", 0.2)  # ty: ignore[invalid-argument-type]
    )

    work = [t for step, t in zip(chrome.steps, chrome.timeouts, strict=True) if step != "cleanup"]
    assert work
    assert max(work) <= 0.2, f"a step was given a budget of its own: {chrome.timeouts}"


class FakeProjectPage:
    """A page that knows about projects and nothing else.

    The "loads" flag says whether the project's own page comes up: a
    project that resolves but whose page never loads is a project the
    conversation cannot be born in.
    """

    def __init__(self, outcome: ProjectOutcome | None, *, loads: bool = True) -> None:
        self.outcome = outcome
        self.loads = loads
        self.opened: list[str] = []

    async def ensure_project(self, name: str, timeout: float) -> ProjectOutcome:
        if self.outcome is None:
            return ProjectOutcome(creation=Creation.NOT_CREATED, detail="no project")
        return self.outcome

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


def test_an_unconfirmed_creation_stops_the_run_before_the_prompt() -> None:
    """A creation nobody saw is not a project to file the conversation into.

    The project may exist: the run cannot say that it does not, and it does
    not create a second one to find out.
    """
    page = FakeProjectPage(
        ProjectOutcome(creation=Creation.UNKNOWN, detail="the list of projects did not render")
    )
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

    assert raised.value.submitted is Submitted.no
    assert "no second project" in raised.value.message
    assert page.opened == [], "the run went on without a project to file into"


def test_a_project_page_that_does_not_load_stops_the_run_before_the_prompt() -> None:
    """The conversation must be born inside the project, so nothing is sent.

    There is no plain-chat fallback: a chat outside the project would
    answer a different question than the one that was asked.
    """
    page = FakeProjectPage(ProjectOutcome(id="gizmo-1", creation=Creation.NOT_CREATED), loads=False)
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


def test_a_cancelled_browser_is_not_a_soft_answer() -> None:
    """A run that was stopped says it was stopped.

    The browser was cancelled, so it never said anything about the
    project. Turning that into "the project is not there" would be a
    fact the run did not learn -- and a cancelled run would look like a
    failed one.
    """
    chrome = FatalChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
        step="lookup",
        kind=ErrorKind.cancelled,
    )

    with pytest.raises(AppError) as raised:
        asyncio.run(
            ChromeUsePage(chrome).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert raised.value.kind is ErrorKind.cancelled
    assert raised.value.status is RequestStatus.cancelled


def test_a_browser_that_timed_out_is_not_a_soft_answer() -> None:
    """A browser that never answered says nothing about the project.

    A timeout is not proof that the project is not there: it is proof
    that nobody answered. The kind survives the run, so the caller sees
    a timeout and not an absence.
    """
    chrome = FatalChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
        step="lookup",
        kind=ErrorKind.timeout,
    )

    with pytest.raises(AppError) as raised:
        asyncio.run(
            ChromeUsePage(chrome).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert raised.value.kind is ErrorKind.timeout
    assert raised.value.status is RequestStatus.failed


def test_a_cancelled_lookup_is_not_a_missing_project() -> None:
    """The lookup says nothing, so it does not say "no project"."""
    chrome = FatalChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
        step="lookup",
        kind=ErrorKind.cancelled,
    )

    with pytest.raises(AppError) as raised:
        asyncio.run(
            ChromeUsePage(chrome).find_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert raised.value.kind is ErrorKind.cancelled


def test_a_cancelled_membership_check_is_not_an_unknown() -> None:
    """A page that says nothing is not a page that says "elsewhere".

    The membership of a conversation is a fact the run reports to the
    caller, and the caller stops the run on it. A cancelled check has to
    stay a cancellation: as an unknown it would stop the run with a
    message about the page instead of about the stop.
    """
    chrome = FatalChrome(
        {"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]},
        step="member",
        kind=ErrorKind.cancelled,
    )

    with pytest.raises(AppError) as raised:
        asyncio.run(
            ChromeUsePage(chrome).verify_membership(  # ty: ignore[invalid-argument-type]
                "convo-1", "chatgpt-use", 5.0
            )
        )

    assert raised.value.kind is ErrorKind.cancelled


def test_a_cancelled_browser_gives_the_claim_back(paths: Paths) -> None:
    """The right was taken and nothing was pressed: the right goes back.

    The cancellation came before the create control was handed to the
    browser, so no project can have been made. The claim goes back, and
    the cancellation keeps travelling: it is not an outcome of the flow.
    """
    projects = ProjectState(paths)
    chrome = FatalChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]},
        step="lookup",
        nth=2,
        kind=ErrorKind.cancelled,
    )

    with pytest.raises(AppError) as raised:
        asyncio.run(
            ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert raised.value.kind is ErrorKind.cancelled
    assert projects.pending("chatgpt-use") is None, "the claim was left behind"

    # The next run may take the right again, and it does.
    second = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )
    outcome = asyncio.run(
        ChromeUsePage(second, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.CREATED
    assert outcome.id == "gizmo-2"


def test_a_cancelled_browser_keeps_the_claim_of_a_pressed_control(paths: Paths) -> None:
    """The create control was handed over: the claim stays.

    The browser was cancelled with the control in its hands, so the
    control may have been pressed. A claim that was given back here
    would let the next run make a second project of that name.
    """
    projects = ProjectState(paths)
    chrome = FatalChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
            ]
        ),
        fail_click=True,
        kind=ErrorKind.cancelled,
    )

    with pytest.raises(AppError) as raised:
        asyncio.run(
            ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert raised.value.kind is ErrorKind.cancelled
    assert chrome.clicks, "the create control was never pressed"
    assert projects.pending("chatgpt-use") is not None, "the claim was given back"

    next_run = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )
    again = asyncio.run(
        ChromeUsePage(next_run, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.UNKNOWN, again.detail
    assert next_run.clicks == [], "a second project with the same name was created"
    assert "open_new" not in next_run.steps, "the create control was pressed again"


def test_a_creation_that_could_not_be_written_down_is_reported(paths: Paths) -> None:
    """The project is there, and the note of it is not.

    The page showed the project, so it exists and the run uses it. The
    note of the creation could not be written, so the claim stays -- a
    second project of that name is not made -- and the run says what it
    could not write down. The user has to know that the next run will
    not see what this one saw.
    """

    class BrokenState(ProjectState):
        """A state whose note cannot be written."""

        def confirm(self, name: str, project_id: str, at: float | None = None) -> None:
            raise ProjectStateError("the note could not be written")

    projects = BrokenState(paths)
    chrome = FakeChrome(
        _create_answers(
            lookup=[
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": True, "id": "gizmo-2", "count": 1},
            ]
        )
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.id == "gizmo-2", "the project the page showed was thrown away"
    assert outcome.creation is Creation.CREATED
    assert "written down" in outcome.detail, outcome.detail
    assert projects.pending("chatgpt-use") is not None, "the claim was given back"

    # The next run does not make a second project of that name.
    next_run = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-2", "count": 1}]})
    again = asyncio.run(
        ChromeUsePage(next_run, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.id == "gizmo-2"
    assert again.creation is Creation.NOT_CREATED
    assert next_run.clicks == [], "a second project with the same name was created"

    # The file works again: the note of the creation is settled.
    working = ProjectState(paths)
    settled = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-2", "count": 1}]})
    asyncio.run(
        ChromeUsePage(settled, working).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )
    note = working.lookup_state("chatgpt-use")
    assert note.pending is None, "the claim was not settled"
    assert note.created is not None, "the creation was not written down"
    assert note.created.project_id == "gizmo-2"


def test_the_run_tells_the_user_about_a_creation_it_could_not_write_down() -> None:
    """The diagnostic reaches the user, not only the flow."""
    page = FakeProjectPage(
        ProjectOutcome(
            id="gizmo-1",
            creation=Creation.CREATED,
            detail="the creation could not be written down",
        )
    )
    conversation = Conversation(page, project="chatgpt-use")  # ty: ignore[invalid-argument-type]
    said: list[str] = []

    asyncio.run(
        enter_project(
            conversation,
            page,  # ty: ignore[invalid-argument-type]
            "chatgpt-use",
            Deadline.in_seconds(5.0),
            said.append,
        )
    )

    assert any("could not be written down" in message for message in said), said


def test_a_note_that_cannot_be_read_is_reported(paths: Paths) -> None:
    """The page showed the project, and the note of it cannot be read.

    The same thing said the other way round: the note cannot be read, so
    the run cannot settle the name -- and it says so instead of keeping
    quiet about it.
    """

    class UnreadableState(ProjectState):
        """A state whose note cannot be read."""

        def lookup_state(self, name: str) -> ProjectNote:
            raise ProjectStateError("the note could not be read")

    projects = UnreadableState(paths)
    chrome = FakeChrome({"lookup": [{"ok": True, "id": "gizmo-1", "count": 1}]})

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.id == "gizmo-1", "the project the page showed was thrown away"
    assert "could not be read" in outcome.detail, outcome.detail


class StuckState(ProjectState):
    """A state whose note cannot be written back.

    The claim of a name is written in the note, and giving it back is a
    write of the same file: a lock that cannot be taken, or a disk that
    says no, leaves the claim where it is.
    """

    def release(self, name: str, token: str) -> bool:
        raise ProjectStateError("the note could not be written")


@pytest.mark.parametrize("step", ["open_new", "name_field"])
def test_a_claim_that_could_not_be_given_back_is_reported(paths: Paths, step: str) -> None:
    """The name is blocked, and the run says that it is blocked.

    Nothing was pressed, so the claim was to be given back -- and the
    write of the note failed. The claim stays: that is what keeps the
    next run from making a second project of that name. But the user has
    to know that the name is blocked until the note is fixed by hand.
    """
    projects = StuckState(paths)
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
            ],
            "open_new": (
                [{"ok": True}] if step == "name_field" else [{"ok": False, "error": "refused"}]
            ),
            "name_field": [{"ok": False, "error": "refused"}],
        }
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.NOT_CREATED, "the outcome of the flow changed"
    assert step in chrome.steps, "the run did not reach the step that refused"
    assert "could not be given back" in outcome.detail, outcome.detail
    assert "chatgpt-use" in outcome.detail, outcome.detail
    assert str(projects.path) in outcome.detail, outcome.detail
    assert projects.pending("chatgpt-use") is not None, "the claim was taken away"

    # The next run reconciles the name instead of pressing Create again.
    next_run = FakeChrome(
        {"lookup": [{"ok": False, "error": "no project", "count": 0, "ready": True}]}
    )
    again = asyncio.run(
        ChromeUsePage(next_run, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert again.creation is Creation.UNKNOWN, again.detail
    assert next_run.clicks == [], "a second project with the same name was created"
    assert "open_new" not in next_run.steps, "the create control was pressed again"


def test_a_claim_that_was_given_back_says_nothing(paths: Paths) -> None:
    """The ordinary case stays ordinary: no claim, no warning."""
    projects = ProjectState(paths)
    chrome = FakeChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
            ],
            "open_new": [{"ok": False, "error": "the page refused"}],
        }
    )

    outcome = asyncio.run(
        ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
            "chatgpt-use", 5.0
        )
    )

    assert outcome.creation is Creation.NOT_CREATED
    assert outcome.detail == "the create control was not pressed", outcome.detail
    assert projects.pending("chatgpt-use") is None, "the claim was left behind"


def test_a_cancellation_does_not_hide_a_claim_that_could_not_be_given_back(
    paths: Paths,
) -> None:
    """The run that was stopped keeps saying it was stopped.

    The release of the claim failed on the way out, and the run was
    stopped there. The failure of the release is a diagnostic: it does
    not replace the cancellation, and the claim stays.
    """
    projects = StuckState(paths)
    chrome = CancelChrome(
        {
            "lookup": [
                {"ok": False, "error": "no project", "count": 0, "ready": True},
                {"ok": False, "error": "no project", "count": 0, "ready": True},
            ]
        },
        step="open_new",
    )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            ChromeUsePage(chrome, projects).ensure_project(  # ty: ignore[invalid-argument-type]
                "chatgpt-use", 5.0
            )
        )

    assert projects.pending("chatgpt-use") is not None, "the claim was taken away"
