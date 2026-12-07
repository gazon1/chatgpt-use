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
from enum import Enum
from typing import Any

from .js_assets import json_value, render
from .scripts import BrowserAction, ScriptRunner, as_bool, as_int, as_text, until_read
from .ui_steps import UiOperation, UiSteps

__all__ = ["Membership", "ProjectUi", "js_project_ui"]

#: How long a membership read waits for the page to settle.
MEMBER_WINDOW = 10.0


def js_project_ui(
    step: str,
    name: str = "",
    convo_id: str = "",
    gizmo_id: str = "",
    operation_id: str = "",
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


def _membership(data: dict[str, Any]) -> Membership:
    """The membership a page answered with."""
    state = as_text(data.get("state"))
    if state == "member" or as_bool(data.get("member")):
        return Membership.MEMBER
    if state == "not_member":
        return Membership.NOT_MEMBER
    return Membership.UNKNOWN


class ProjectUi(UiSteps):
    """The Project operations, through the page's own controls."""

    def __init__(self, run: ScriptRunner, click: BrowserAction | None = None) -> None:
        super().__init__(run, _render, click=click)

    async def ensure_project(self, name: str, deadline: float) -> tuple[str, bool] | None:
        """The id of the project called `name`, created through the UI if needed.

        The lookup is by exact display name in the page's own list of
        projects. A project that is only nearly named is not the one asked
        for, and two projects with that name are ambiguous -- neither of them
        is picked. `None` means the project could not be found or created,
        and the caller must not go on as if it had.

        A project is created only when the page's own list of projects has
        rendered and does not hold the name. A list that has not rendered
        yet says nothing, and creating then would leave two projects with
        one name (issue #70).

        The creation is a creation only when the page shows it afterwards:
        the list may still hold what it held before the create, and a
        project that cannot be seen is not one this run can vouch for.
        """
        async with self.operation(deadline) as op:
            found, ambiguous, rendered = await self._await_list(op, name, deadline)
            if ambiguous:
                # Two projects with that name: neither is the one asked for, and
                # creating a third would only hide the problem.
                return None
            if found is not None:
                return found, False
            if not rendered:
                # The list never rendered: the absence of the name is not
                # evidence, so nothing is created.
                return None
            if not await self._create(op, name, deadline):
                return None
            found, ambiguous = await self._await_name(op, name, deadline)
            if ambiguous or found is None:
                # The project was created but the page does not show it: the
                # run cannot say which project it made.
                return None
            return found, True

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

    async def file_into_project(
        self, convo_id: str, gizmo_id: str, name: str, deadline: float
    ) -> bool:
        """Move the conversation into the project, through the page's own UI.

        The chat's menu, its move-to-project entry, the project in the
        picker -- and then the membership is read back. A move that cannot
        be seen is not a move, so the answer is false.

        The membership is read BEFORE the move as well: a conversation that
        is already in the project is not moved again, and a read-back that
        cannot tell our move from a state we found is no proof at all. A
        page that cannot say where the conversation lives is not a page to
        move it on: an unknown membership moves nothing.
        """
        async with self.operation(deadline) as op:
            state = await self._membership_of(
                op, deadline, convo_id=convo_id, gizmo_id=gizmo_id, name=name
            )
            if state is Membership.MEMBER:
                return True
            if state is Membership.UNKNOWN:
                # The page has not shown where the conversation lives. It may
                # be in the project already, and a move on that ground would
                # change something this run cannot vouch for.
                return False
            if not await op.run_step("menu", convo_id=convo_id, gizmo_id=gizmo_id):
                return False
            if not await op.run_step("move", convo_id=convo_id, gizmo_id=gizmo_id):
                return False
            if not await op.run_step("pick", name=name, convo_id=convo_id, gizmo_id=gizmo_id):
                return False
            return await self._is_member(
                op, deadline, convo_id=convo_id, gizmo_id=gizmo_id, name=name
            )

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

    async def _create(self, op: UiOperation, name: str, deadline: float) -> bool:
        """Create the project through the page's own controls.

        Three reads of the page: the new-project control, the name field of
        the dialog it opens, and the dialog's own create control. A control
        that has not appeared yet is waited for; one that fails outright
        ends the creation -- a project made any other way would not be one
        this run can vouch for.
        """
        if not await op.run_step("open_new", name=name):
            return False
        if not await op.run_step("name_field", expect=name, name=name):
            return False
        return await op.run_step("confirm", name=name)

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

    async def _is_member(self, op: UiOperation, deadline: float, **cfg: str) -> bool:
        """Is the conversation in the project? Read back from the page.

        A read: it waits for the page to show the membership, and it is
        asked at least once even when the deadline is gone -- a read changes
        nothing, and its answer is the one the caller has to report.
        """

        async def attempt() -> dict[str, Any]:
            return await op.probe("member", True, **cfg)

        data = await until_read(deadline, attempt, lambda d: _membership(d) is Membership.MEMBER)
        return _membership(data) is Membership.MEMBER
