"""The Project UI: look a project up, create it, file a conversation in.

Issue #70 put three operations on the page's own controls: the list of
projects, the new-project dialog, and the chat menu that files a
conversation into a project. They live together here because they share one
DOM -- the one `ui/project_ui.js` walks.

The class holds no browser and no timer of its own: it takes the page's
script port and the deadline of the operation it belongs to, and every step
of the flow gets what is left of it. The machinery of a step -- the probe,
the press, the read-back, the cleanup -- is `ui_steps.py`'s; the steps
themselves and the rules of the flow are this class's.

Every public call is ONE operation. The operation has its own id, and the
state its steps leave on the page belongs to it: a second run in the same
tab starts from nothing, and the cleanup of one run does not touch the
state of another.

Two rules hold the flow together.

A read and a change are not the same thing. A read may be asked once more
after the deadline is gone -- it changes nothing, and its answer is what
the caller has to report. A change is not started at all once the deadline
is gone: a click that lands after the deadline is a click nobody asked for.

A step that changes the page is asked once. A step that reports `wait` has
touched nothing -- the control it needs is not on the page yet -- and asking
again is safe. A step that fails outright is not asked again: it may have
clicked something, and a second click would do it twice.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from ...domain.models import ProjectStateError
from ...infrastructure.projects import PendingProject, ProjectState
from .js_assets import json_value, render
from .scripts import BrowserAction, ScriptRunner, as_int, as_text, until_read
from .ui_steps import UiOperation, UiSteps

__all__ = ["Creation", "Membership", "ProjectOutcome", "ProjectUi", "js_project_ui"]

#: How long a membership read waits for the page to settle.
MEMBER_WINDOW = 10.0


def js_project_ui(
    step: str,
    name: str = "",
    convo_id: str = "",
    gizmo_id: str = "",
    operation_id: str = "",
    stale: str = "",
) -> str:
    """One page script for the Project operations, with the step baked in.

    The steps are the flow of one operation -- look the project up, create
    it, file a conversation into it -- and each of them reads the page's own
    controls. They share one file because they share one DOM: the page's
    list of projects, its new-project dialog, and the chat menu that files
    a conversation into a project.

    The operation's id is baked in as well: the page keeps the state of
    every operation apart, so one run cannot read -- or take -- what
    another run left behind.
    """
    return render(
        "project_ui.js",
        __CGU_STEP__=json_value(step),
        __CGU_NAME__=json_value(name),
        __CGU_CONVO_ID__=json_value(convo_id),
        __CGU_GIZMO_ID__=json_value(gizmo_id),
        __CGU_OP_ID__=json_value(operation_id),
        __CGU_STALE__=json_value(stale),
    )


def _render(step: str, operation_id: str, cfg: dict[str, str]) -> str:
    """The page script of one step of the Project flow."""
    return js_project_ui(step, operation_id=operation_id, **cfg)


class Membership(Enum):
    """What the page says about where a conversation lives.

    Three answers, not two. "Not in the project" and "the page has not
    shown the conversation yet" are not the same thing, and only the first
    of them may move a conversation.
    """

    MEMBER = "member"
    NOT_MEMBER = "not_member"
    UNKNOWN = "unknown"


class Creation(Enum):
    """What a run knows about the creation of a project.

    Three answers, not two. A creation that was pressed and never
    confirmed is not a creation that did not happen: the difference
    between one project with a name and two is made here, not guessed
    at later.
    """

    CREATED = "created"
    """The run created it, and the page shows it."""

    NOT_CREATED = "not_created"
    """The run did not create it: the page showed it already, or the
    page's list of projects rendered and does not hold it."""

    UNKNOWN = "unknown"
    """The create control was pressed and the outcome could not be
    established. The project may exist -- and no second one is made."""


@dataclass(frozen=True, slots=True)
class ProjectOutcome:
    """What the page could say about the project that was asked for."""

    #: The id of the project, when the page showed it.
    id: str = ""
    #: What the run knows about the creation of it.
    creation: Creation = Creation.UNKNOWN
    #: Why the answer is what it is.
    detail: str = ""


def _membership(data: dict[str, Any]) -> Membership:
    """The membership a page answered with.

    The page says it in two ways -- the state and the flag -- and the two
    have to agree. An answer that contradicts itself is not an answer: it
    is a page that said two things at once, and the membership it claims
    is not established. The boundary of the trust is here, and a
    contradiction at it is an unknown, not a choice between the two.
    """
    state = as_text(data.get("state"))
    flag = data.get("member")
    says = flag if isinstance(flag, bool) else None
    if state == "member":
        if says is False:
            return Membership.UNKNOWN
        return Membership.MEMBER
    if state == "not_member":
        if says is True:
            return Membership.UNKNOWN
        return Membership.NOT_MEMBER
    if state == "unknown":
        return Membership.UNKNOWN
    # The page said no state: only the flag is left, and a flag of its own
    # cannot say that the conversation is somewhere else -- only that it
    # is in the project.
    if says is True:
        return Membership.MEMBER
    return Membership.UNKNOWN


def _when(at: float) -> str:
    """The moment of a run, in words a person can read."""
    return datetime.fromtimestamp(at, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


class ProjectUi(UiSteps):
    """The Project operations, through the page's own controls."""

    def __init__(
        self,
        run: ScriptRunner,
        click: BrowserAction | None = None,
        projects: ProjectState | None = None,
    ) -> None:
        super().__init__(run, _render, click=click)
        #: What the tool remembers about a creation it could not confirm.
        self._projects = projects or ProjectState()

    async def ensure_project(self, name: str, deadline: float) -> ProjectOutcome:
        """The project called `name`, created through the UI if needed.

        The lookup is by exact display name in the page's own list of
        projects. A project that is only nearly named is not the one asked
        for, and two projects with that name are ambiguous -- neither of them
        is picked.

        A project is created only when the page's own list of projects has
        rendered and does not hold the name. A list that has not rendered
        yet says nothing, and creating then would leave two projects with
        one name (issue #70).

        The creation is a creation only when the page shows it afterwards:
        the list may still hold what it held before the create, and a
        project that cannot be seen is not one this run can vouch for.
        When the create control was pressed and the page never showed the
        project, the outcome is UNKNOWN -- the project may exist -- and the
        run keeps the claim it took: the next run reconciles that claim
        instead of pressing Create a second time, because a second project
        with the same name is not a smaller mistake than an unknown one.

        The claim is taken BEFORE the create control is handed to the
        browser, and the taking is one atomic step under the lock the
        notes use: two runs that want the same name cannot both hold the
        right, so the create control is pressed once. The claim is given
        back when the page shows the project, or when it is established
        that nothing was pressed -- and it is NOT given back because it is
        old: an unknown outcome does not become safe to repeat because
        time passed.
        """
        async with self.operation(deadline) as op:
            found, ambiguous, rendered = await self._await_list(op, name, deadline)
            if ambiguous:
                # Two projects with that name: neither is the one asked for, and
                # creating a third would only hide the problem.
                return ProjectOutcome(
                    creation=Creation.NOT_CREATED,
                    detail=f"two projects are named {name!r}",
                )
            if found is not None:
                # The project is there. A creation of it that was never
                # confirmed is settled now: the page shows the project.
                self._release(name)
                return ProjectOutcome(id=found, creation=Creation.NOT_CREATED)
            if not rendered:
                # The list never rendered: the absence of the name is not
                # evidence, so nothing is created -- and nothing is claimed.
                return ProjectOutcome(
                    creation=Creation.UNKNOWN,
                    detail="the list of projects did not render",
                )
            try:
                pending = self._pending(name)
            except ProjectStateError:
                # The state of the pending creations could not be read, so
                # the run cannot say that no creation of this name is in
                # flight. Nothing is created on that ground.
                return ProjectOutcome(
                    creation=Creation.UNKNOWN,
                    detail="the pending creations could not be read",
                )
            if pending is not None:
                # RECONCILIATION. A previous run took the right to create
                # this project and never learned what came of it. The
                # page's list has rendered and does not show the project,
                # so the outcome of that creation is still not established
                # -- and a second project with the same name is not
                # created on the strength of it. The claim is NOT given
                # back because it is old: an unknown outcome does not
                # become safe to repeat because time passed.
                note = self._projects.path
                how = (
                    f"; the note is in {note}"
                    if note is not None
                    else "; the note is kept in this process only"
                )
                return ProjectOutcome(
                    creation=Creation.UNKNOWN,
                    detail=(
                        f"a run of {_when(pending.at)} took the right to create {name!r} "
                        "and never learned whether the project was made, and the list "
                        "does not show it now; no second project with that name is created"
                        f"{how}"
                    ),
                )
            try:
                claimed = self._claim(name)
            except ProjectStateError:
                # The right to create the project could not be taken, so
                # the run cannot say that nobody else is creating it. No
                # create control is pressed on that ground.
                return ProjectOutcome(
                    creation=Creation.UNKNOWN,
                    detail="the right to create the project could not be taken",
                )
            if not claimed:
                # Another run holds the right: it is creating the project,
                # or it cannot tell what came of it. Either way this run
                # does not press the create control.
                return ProjectOutcome(
                    creation=Creation.UNKNOWN,
                    detail=(
                        f"another run holds the right to create {name!r}; "
                        "no second project with that name is created"
                    ),
                )
            pressed, confirmed = await self._create(op, name, deadline)
            if not pressed:
                # Nothing was pressed that could have made a project.
                return ProjectOutcome(
                    creation=Creation.NOT_CREATED,
                    detail="the create control was not pressed",
                )
            found, ambiguous = await self._await_name(op, name, deadline)
            if ambiguous or found is None:
                # The project was created but the page does not show it: the
                # run cannot say which project it made. The claim stays, so
                # that the next run reconciles it instead of creating a
                # second project with the same name.
                how = "; the page confirmed the press" if confirmed else ""
                return ProjectOutcome(
                    creation=Creation.UNKNOWN,
                    detail=(
                        f"the project {name!r} was created and the list of projects "
                        f"does not show it yet{how}"
                    ),
                )
            self._release(name)
            return ProjectOutcome(id=found, creation=Creation.CREATED)

    async def find_project(self, name: str, deadline: float) -> str | None:
        """The id of the project called `name`, if the page's own list holds it.

        A lookup, never a creation: this is what a caller that must not
        change anything asks. `None` means the page does not show a
        project of that name -- which includes "the list has not rendered",
        because neither state gives a project to work with.
        """
        async with self.operation(deadline) as op:
            found, ambiguous, _ = await self._await_list(op, name, deadline)
            if ambiguous:
                return None
            return found

    async def verify_membership(self, convo_id: str, name: str, deadline: float) -> Membership:
        """Where the page says the conversation lives, in the project `name`.

        The project is looked up, never created: a run that must not change
        anything may not leave a new project behind. The membership itself
        is read from the page, and only from a page that is actually about
        this conversation and this project -- a link the app left behind in
        a sidebar is not proof (issue #72).

        The answer is the three-valued one, and it stays three-valued on
        the way out: "not in the project" and "the page cannot say" are
        different facts, and a caller that cannot tell them apart moves a
        conversation on the strength of a page that said nothing.

        An entry in the listing of the project is not membership on its
        own: an entry of an earlier render looks exactly like a current
        one, so a listing that holds the conversation in ONE rendering
        says UNKNOWN. The membership is claimed by the page that IS the
        conversation, by the breadcrumb of its own page, or by two
        independent renderings of the listing that agree about it.
        """
        gizmo = await self.find_project(name, deadline)
        if not gizmo:
            return Membership.UNKNOWN
        window = min(deadline, time.monotonic() + MEMBER_WINDOW)
        async with self.operation(window) as op:
            state = await self._membership_of(
                op, window, convo_id=convo_id, gizmo_id=gizmo, name=name
            )
        return state

    async def _await_list(
        self, op: UiOperation, name: str, deadline: float
    ) -> tuple[str | None, bool, bool]:
        """The id of the project called `name`, whether the name is ambiguous,
        and whether the page's own list of projects has rendered.

        The list may still be rendering, so the lookup repeats until the
        deadline -- but it always asks at least once. It stops as soon as the
        name is found, the name is ambiguous, or the list has rendered:
        after that the absence of the name is evidence. An ambiguous name
        ends it at once: repeating it would not make two projects with one
        name less ambiguous.
        """

        async def attempt() -> dict[str, Any]:
            return await op.probe("lookup", True, name=name)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or as_int(data.get("count")) > 1 or bool(data.get("ready"))

        data = await until_read(deadline, attempt, done)
        if data.get("ok"):
            return as_text(data.get("id")), False, True
        return None, as_int(data.get("count")) > 1, bool(data.get("ready"))

    async def _await_name(
        self, op: UiOperation, name: str, deadline: float
    ) -> tuple[str | None, bool]:
        """The id of the project called `name`, once the page shows it.

        The wait is for the name itself, not for the list: a list that has
        rendered may still hold what it held before the create, and a
        project that is not there yet is not the one that was made.
        """

        async def attempt() -> dict[str, Any]:
            return await op.probe("lookup", True, name=name)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or as_int(data.get("count")) > 1

        data = await until_read(deadline, attempt, done)
        if data.get("ok"):
            return as_text(data.get("id")), False
        return None, as_int(data.get("count")) > 1

    async def _create(self, op: UiOperation, name: str, deadline: float) -> tuple[bool, bool]:
        """Create the project through the page's own controls.

        Three reads of the page: the new-project control, the name field of
        the dialog it opens, and the dialog's own create control. A control
        that has not appeared yet is waited for; one that fails outright
        ends the creation -- a project made any other way would not be one
        this run can vouch for.

        The answer is whether the create control was PRESSED, and whether
        the page confirmed it. The create control is the one control that
        may make a project, so it is the one control whose outcome has to
        be known: a control that was pressed and never confirmed leaves the
        run unable to say whether the project exists -- and the claim of
        the name stays with it, so that the next run does not press it a
        second time.

        The claim is given back when it is established that nothing was
        pressed: no project was made, and the next run may create it.
        """
        if not await op.run_step("open_new", name=name):
            self._release(name)
            return False, False
        if not await op.run_step("name_field", expect=name, name=name):
            self._release(name)
            return False, False
        confirmed, pressed = await op.press_step("confirm", name=name)
        if not pressed:
            # Nothing was pressed: no project was made, and the claim goes
            # back to the pool.
            self._release(name)
        return pressed, confirmed

    def _pending(self, name: str) -> PendingProject | None:
        """The creation of `name` that was never confirmed, if there is one.

        A state that cannot be read is not a state that says nothing
        happened: it is a state this tool cannot trust, and the run has to
        say so instead of creating a project that may already be there.
        """
        return self._projects.pending(name)

    def _release(self, name: str) -> None:
        """Give the claim of `name` back: it was settled, or nothing was pressed."""
        try:
            self._projects.clear(name)
        except ProjectStateError:
            # The claim stays: the next run reconciles it instead of
            # creating a second project with the same name.
            return

    def _claim(self, name: str) -> bool:
        """Take the right to create the project called `name`.

        The right is taken before the create control is handed to the
        browser, and the taking happens under the lock the notes use: two
        runs cannot both hold it, so the create control is pressed once.

        The answer is whether this run took the right. A state that cannot
        be read or written is not a state that says nobody else is
        creating the project, and the run says so instead of creating it.
        """
        return self._projects.claim(name)

    async def _membership_of(self, op: UiOperation, deadline: float, **cfg: str) -> Membership:
        """Where the page says the conversation lives.

        A read: it waits for the page to say something definite, and it is
        asked at least once even when the deadline is gone -- a read changes
        nothing, and its answer is the one the caller has to report.
        """

        async def attempt() -> dict[str, Any]:
            return await op.probe("member", True, **cfg)

        def done(data: dict[str, Any]) -> bool:
            return _membership(data) is not Membership.UNKNOWN

        data = await until_read(deadline, attempt, done)
        return _membership(data)
