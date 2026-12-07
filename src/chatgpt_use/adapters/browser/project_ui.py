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

import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from ...domain.errors import AppError
from ...domain.models import ProjectStateError
from ...infrastructure.projects import CreatedProject, ProjectNote, ProjectState
from .js_assets import json_value, render
from .scripts import BrowserAction, ScriptRunner, as_int, as_text, until_read
from .ui_steps import UiOperation, UiSteps, rethrow_fatal_browser_error

__all__ = ["Creation", "Membership", "ProjectOutcome", "ProjectUi", "js_project_ui"]

#: How long a membership read waits for the page to settle.
MEMBER_WINDOW = 10.0

logger = logging.getLogger(__name__)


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
    #: Why the answer is what it is -- and, when the answer is a project
    #: the page showed, what the run could not write down about it.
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


def _read_lookup(data: dict[str, Any]) -> tuple[str | None, bool, bool]:
    """What a lookup answered: the id, whether the name is ambiguous, and
    whether the list of projects has rendered.

    A list that has not rendered says nothing about the name: the absence
    of the name in it is not evidence, and the run does not create on that
    ground.
    """
    if data.get("ok"):
        return as_text(data.get("id")), False, True
    return None, as_int(data.get("count")) > 1, bool(data.get("ready"))


def _when(at: float) -> str:
    """The moment of a run, in words a person can read."""
    return datetime.fromtimestamp(at, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _join(*parts: str) -> str:
    """The parts of a detail that are there, in one string."""
    return "; ".join(part for part in parts if part)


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
        right, so the create control is pressed once. Every claim carries
        a token, and only the run that took the claim may give it back:
        the claim is given back on every outcome that is known to be
        BEFORE the create control was handed to the browser -- a list that
        does not render after the claim, a page that cannot answer, a
        dialog that did not open -- because nothing was pressed and so no
        project can have been made. It is NOT given back when the press
        may have happened, and it is NOT given back because it is old: an
        unknown outcome does not become safe to repeat because time passed.

        When the page SHOWS the project, the claim does not go: it becomes
        the confirmed creation, with the id of the project, in one write.
        Any run may do that -- the claim it replaces may be the claim of
        another run, and the page settles the name for everybody. The
        confirmed creation is not dropped because one page showed the
        project: the list of another tab may still show what it showed
        before the creation, and a run whose list is behind must not make
        a second project of that name.

        The list is read AGAIN after the claim, because the world may
        have moved while the right was being taken: another run may have
        created the project in between, and the list this run read first
        may still show what it showed before that. A creation that the
        page confirmed is remembered in the notes with the id of the
        project, so a run whose own list is behind does not make a second
        project of that name either.
        """
        try:
            async with self.operation(deadline) as op:
                return await self._scenario(op, name, deadline)
        except AppError as exc:
            # The page holds more state than it can be asked to give back,
            # so the run cannot work on it: nothing is created, and the
            # run says what it cannot tell.
            #
            # A timeout and a cancellation are NOT that: the browser did
            # not answer at all, so the run knows nothing about the
            # project. They are raised, so that a cancelled run stays a
            # cancelled run and a browser that never answered is not
            # answered with "the project is not there".
            rethrow_fatal_browser_error(exc)
            return ProjectOutcome(creation=Creation.UNKNOWN, detail=exc.message)

    async def _scenario(self, op: UiOperation, name: str, deadline: float) -> ProjectOutcome:
        """The one scenario of a name: look it up, take the right, look
        again, and only then create it.

        The order matters, and it is the whole point of the flow:

        1. the list is read -- the project may be there already;
        2. the right to create it is TAKEN, before the create control is
           handed to the browser, so that two runs cannot both press it;
        3. the list is read AGAIN, because the world may have moved
           while the right was being taken: another run may have created
           the project in the meantime, and the list this run looked at
           first may still show what it showed before that;
        4. only then the create control is pressed.

        The second read is a fresh read of the page, not the answer of
        the first one. What the two runs cannot settle between them is
        settled by the state file: the right to create a name is taken
        once, and a creation that the page confirmed is remembered, so a
        run that cannot see the project does not make a second one of
        that name.
        """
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
            # confirmed is settled now: the page shows the project, so a
            # claim of that name -- of this run or of another -- becomes
            # the confirmed creation.
            return ProjectOutcome(
                id=found, creation=Creation.NOT_CREATED, detail=self._observed(name, found)
            )
        if not rendered:
            # The list never rendered: the absence of the name is not
            # evidence, so nothing is created -- and nothing is claimed.
            return ProjectOutcome(
                creation=Creation.UNKNOWN,
                detail="the list of projects did not render",
            )
        try:
            note = self._lookup(name)
        except ProjectStateError:
            # The state of the pending creations could not be read, so
            # the run cannot say that no creation of this name is in
            # flight. Nothing is created on that ground.
            return ProjectOutcome(
                creation=Creation.UNKNOWN,
                detail="the pending creations could not be read",
            )
        if note.created is not None:
            # An earlier run pressed the create control and the page SHOWED
            # the project: the project exists, and this is its id. The list
            # this run read may still show what it showed before that
            # creation -- so the list is asked again, and if it still does
            # not show the project, the run says so. Either way no second
            # project of that name is made.
            fresh = await self._fresh_lookup(op, name)
            if fresh[0] is not None:
                return ProjectOutcome(
                    id=fresh[0],
                    creation=Creation.NOT_CREATED,
                    detail=self._observed(name, fresh[0]),
                )
            return ProjectOutcome(
                creation=Creation.UNKNOWN,
                detail=self._confirmed_detail(note.created),
            )
        if note.pending is not None:
            # RECONCILIATION. A previous run took the right to create
            # this project and never learned what came of it. The
            # page's list has rendered and does not show the project,
            # so the outcome of that creation is still not established
            # -- and a second project with the same name is not
            # created on the strength of it. The claim is NOT given
            # back because it is old: an unknown outcome does not
            # become safe to repeat because time passed.
            return ProjectOutcome(
                creation=Creation.UNKNOWN,
                detail=(
                    f"a run of {_when(note.pending.at)} took the right to create {name!r} "
                    "and never learned whether the project was made, and the list "
                    "does not show it now; no second project with that name is created"
                    f"{self._where}"
                ),
            )
        try:
            token = self._claim(name)
        except ProjectStateError:
            # The right to create the project could not be taken, so
            # the run cannot say that nobody else is creating it. No
            # create control is pressed on that ground.
            return ProjectOutcome(
                creation=Creation.UNKNOWN,
                detail="the right to create the project could not be taken",
            )
        if token is None:
            # Another run holds the right -- or has taken it and used it
            # since the list was read. The list is asked again: it may
            # have caught up with the project that was made in the
            # meantime. Either way this run does not press the create
            # control: the right to create a name is taken once, and the
            # list of this tab may still show what it showed before the
            # other run created the project.
            fresh = await self._fresh_lookup(op, name)
            if fresh[0] is not None:
                return ProjectOutcome(
                    id=fresh[0],
                    creation=Creation.NOT_CREATED,
                    detail=self._observed(name, fresh[0]),
                )
            try:
                made = self._lookup(name).created
            except ProjectStateError:
                made = None
            if made is not None:
                return ProjectOutcome(
                    creation=Creation.UNKNOWN,
                    detail=self._confirmed_detail(made),
                )
            return ProjectOutcome(
                creation=Creation.UNKNOWN,
                detail=(
                    f"another run holds the right to create {name!r}; "
                    "no second project with that name is created"
                ),
            )
        # The right is ours. The list is asked again before anything is
        # created: the run read it before it took the right, and the world
        # may have moved in between.
        #
        # From here on the run holds the right, and the right is given
        # back on every outcome that is KNOWN to be before the create
        # control was handed to the browser: nothing was pressed, so
        # nothing can have made a project, and the next run may look the
        # list up again. It is kept on every outcome that may have
        # pressed it.
        #
        # A run that was STOPPED is such an outcome, when it was stopped
        # before the control was handed over: a cancellation is not an
        # Exception, and a claim that a stopped run left behind is a name
        # that nobody may ever create again.
        try:
            fresh = await self._fresh_lookup(op, name)
        except BaseException:
            # The page cannot say what its list holds -- and a run that
            # was stopped cannot say it either. Nothing was pressed: the
            # right goes back, and the run says that it cannot tell.
            #
            # EVERY exit is caught, a cancellation included: a
            # cancellation is not an Exception, and a claim that a
            # stopped run left behind is a name that nobody may ever
            # create again.
            warning = self._release(name, token)
            if warning:
                # The run that was stopped keeps saying it was stopped:
                # the failure of the release is a diagnostic, not a
                # second reason, and it does not replace the cause.
                logger.warning("%s", warning)
            raise
        if fresh[0] is not None:
            # The project is there after all -- somebody else made it, or
            # the list has caught up. The right is settled by what the
            # page shows: nothing is created, and the next run finds the
            # project.
            return ProjectOutcome(
                id=fresh[0],
                creation=Creation.NOT_CREATED,
                detail=self._observed(name, fresh[0]),
            )
        if fresh[1]:
            warning = self._release(name, token)
            return ProjectOutcome(
                creation=Creation.NOT_CREATED,
                detail=_join(f"two projects are named {name!r}", warning),
            )
        if not fresh[2]:
            # The list does not show what it holds: the run cannot say
            # that the project is not there, and it does not create on
            # that ground. Nothing was pressed, so the right goes back:
            # the next run may look the list up again, and a name that is
            # not blocked by a creation nobody made is not blocked at all.
            warning = self._release(name, token)
            return ProjectOutcome(
                creation=Creation.UNKNOWN,
                detail=_join("the list of projects did not render", warning),
            )
        pressed, confirmed, warning = await self._create(op, name, deadline, token)
        if not pressed:
            # Nothing was pressed that could have made a project.
            return ProjectOutcome(
                creation=Creation.NOT_CREATED,
                detail=_join("the create control was not pressed", warning),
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
        # The page showed the project: it exists, and this is its id.
        # The claim goes and the creation comes, so that a run that
        # cannot see the project does not make a second one of that name.
        return ProjectOutcome(
            id=found, creation=Creation.CREATED, detail=self._observed(name, found)
        )

    async def find_project(self, name: str, deadline: float) -> str | None:
        """The id of the project called `name`, if the page's own list holds it.

        A lookup, never a creation: this is what a caller that must not
        change anything asks. `None` means the page does not show a
        project of that name -- which includes "the list has not rendered",
        because neither state gives a project to work with.
        """
        try:
            async with self.operation(deadline) as op:
                found, ambiguous, _ = await self._await_list(op, name, deadline)
                if ambiguous:
                    return None
                return found
        except AppError as exc:
            # A lookup that cannot run says nothing about the name, and a
            # caller that cannot tell must not act on the absence. A
            # timeout and a cancellation are raised: nobody answered, so
            # the name is unknown -- not absent.
            rethrow_fatal_browser_error(exc)
            return None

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
        try:
            async with self.operation(window) as op:
                return await self._membership_of(
                    op, window, convo_id=convo_id, gizmo_id=gizmo, name=name
                )
        except AppError as exc:
            # The page cannot be asked: the membership is not established.
            # A timeout and a cancellation are raised: the page said
            # nothing, and a cancelled run is not a run whose membership
            # is unknown -- it is a run that was stopped.
            rethrow_fatal_browser_error(exc)
            return Membership.UNKNOWN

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
        return _read_lookup(data)

    async def _fresh_lookup(self, op: UiOperation, name: str) -> tuple[str | None, bool, bool]:
        """The list of projects, read once, NOW.

        A read of the page is cheap and it changes nothing, so it is asked
        even when the deadline is nearly gone. It is asked when the world
        may have moved since the last read -- after the right to create
        the project was taken -- and its answer is what the run goes by.
        """
        data = await op.probe("lookup", True, name=name)
        return _read_lookup(data)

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

    async def _create(
        self, op: UiOperation, name: str, deadline: float, token: str
    ) -> tuple[bool, bool, str]:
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
        second time. The third part of the answer is what the run has to
        tell about a claim it could not give back: the claim stays, the
        name is blocked, and the user has to know it.

        The claim is given back -- by the run that holds it, and only with
        its token -- when it is established that nothing was pressed: no
        project was made, and the next run may create it. The boundary is
        the create control: the steps BEFORE it may only open a dialog
        and write a name, so a failure there leaves no project behind and
        the claim goes back -- and a run that was STOPPED there goes back
        with it, because a cancellation is not an Exception and a stopped
        run pressed nothing. The step that presses it is the boundary
        itself: a failure in it may have made a project, so the claim
        stays, and a cancellation in it is such a failure.
        """
        try:
            if not await op.run_step("open_new", name=name):
                return False, False, self._release(name, token)
            if not await op.run_step("name_field", expect=name, name=name):
                return False, False, self._release(name, token)
        except BaseException:
            # The dialog could not be opened, or the name could not be
            # put in it. Neither of them can have made a project, so the
            # right goes back and the next run may try again.
            #
            # EVERY exit is caught, a cancellation included: a stopped
            # run is a run that pressed nothing, and a claim it left
            # behind is a name that nobody may ever create again. The
            # step that presses the create control is NOT in this block:
            # a cancellation there may have pressed it, and then the
            # claim has to stay.
            warning = self._release(name, token)
            if warning:
                # The run that was stopped keeps saying it was stopped:
                # the failure of the release is a diagnostic, not a
                # second reason, and it does not replace the cause.
                logger.warning("%s", warning)
            raise
        confirmed, pressed = await op.press_step("confirm", name=name)
        # Nothing was pressed: no project was made, and the claim goes back
        # to the pool -- to the run that holds it. A failure IN this step
        # may have pressed the control, and the claim stays: that is the
        # one place where a project may exist without anybody having seen
        # it.
        warning = self._release(name, token) if not pressed else ""
        return pressed, confirmed, warning

    def _lookup(self, name: str) -> ProjectNote:
        """What the notes say about the name: the claim, the creation, or both.

        A state that cannot be read is not a state that says nothing
        happened: it is a state this tool cannot trust, and the run has to
        say so instead of creating a project that may already be there.
        """
        return self._projects.lookup_state(name)

    def _observed(self, name: str, project_id: str) -> str:
        """The page shows the project: a claim of that name becomes a creation.

        The claim may be the claim of ANOTHER run: that run pressed the
        create control and the page showed the result, so the name is
        settled for everybody -- the claim goes and the confirmed creation
        comes, in one write.

        A creation that is written down already stays as it is: one page
        that shows the project does not prove that another page's list has
        caught up, and a run whose list is behind must not make a second
        project of that name.

        The answer is what the run has to tell: empty when the note was
        written, and the reason when it was not. A creation that is not
        written down is a creation the next run cannot see, and the next
        run has to be told about it -- the project is there, and the note
        of it is not.
        """
        try:
            note = self._projects.lookup_state(name)
        except ProjectStateError:
            # The notes cannot be read: nothing is settled, and the claim
            # of that name stays as it is. The run says so: the project
            # is there, and the note of it cannot be read.
            return (
                f"the page shows the project {name!r}, but the note of the pending "
                "creations could not be read, so the creation could not be written "
                "down; the claim stays and no second project with that name is created"
            )
        if note.pending is None:
            # There is no claim to settle: a project that was always there
            # is not a creation to remember.
            return ""
        try:
            self._projects.confirm(name, project_id)
        except ProjectStateError:
            # The creation could not be written down. The claim stays as
            # it is -- and the run says so, because a creation that is not
            # written down is a creation the next run cannot see.
            return (
                f"the page shows the project {name!r}, but the creation could not be "
                "written down; the claim stays and no second project with that name "
                "is created"
            )
        return ""

    @property
    def _where(self) -> str:
        """Where the notes of the pending creations live."""
        note = self._projects.path
        if note is None:
            return "; the note is kept in this process only"
        return f"; the note is in {note}"

    def _confirmed_detail(self, created: CreatedProject) -> str:
        """What the run says about a project the page confirmed once.

        The project exists -- the page showed it -- and the list of this
        tab does not show it now. That is not a licence to make a second
        project of that name, so the run says what it cannot tell. And it
        says how the name is used again, because the note of a confirmed
        creation is not dropped on its own: a list that shows what it
        showed before the creation is not a proof that the project is gone.
        """
        note = self._projects.path
        where = "" if note is None else f" in {note}"
        return (
            f"a run of {_when(created.at)} created {created.name!r} and the page showed it "
            f"as {created.project_id!r}; the list of projects does not show it now, "
            "and no second project with that name is created; if the project was deleted "
            "in ChatGPT, its entry has to be removed from the note"
            f"{where} before the name can be used again"
        )

    def _release(self, name: str, token: str) -> str:
        """Give the claim of `name` back: nothing was pressed.

        Only the run that took the claim gives it back, and only with its
        token: a claim of another run is that run's right, and an old token
        must not drop the claim of a newer run.

        The answer is what the run has to tell: empty when the claim was
        given back, and the reason when it was not. A claim that could
        not be given back is a claim that stays -- the next run reconciles
        it instead of creating a second project of that name -- and the
        user has to know that the name is blocked until the note is fixed
        by hand. The claim is never taken away in any other way.
        """
        try:
            self._projects.release(name, token)
        except ProjectStateError:
            # The claim stays: the next run reconciles it instead of
            # creating a second project with the same name.
            return (
                f"the claim of {name!r} could not be given back: the note could not be "
                f"written{self._where}; the claim stays, the next run reconciles it "
                "instead of creating a second project of that name, and the name is "
                "blocked until the note is fixed by hand"
            )
        return ""

    def _claim(self, name: str) -> str | None:
        """Take the right to create the project called `name`.

        The right is taken before the create control is handed to the
        browser, and the taking happens under the lock the notes use: two
        runs cannot both hold it, so the create control is pressed once.

        The answer is the token of the claim, or nothing at all: the token
        is what this run shows to give the claim back. A state that cannot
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
