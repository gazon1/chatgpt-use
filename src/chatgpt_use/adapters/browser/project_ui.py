"""The Project UI: look a project up, create it, file a conversation in.

Issue #70 put three operations on the page's own controls: the list of
projects, the new-project dialog, and the chat menu that files a
conversation into a project. They live together here because they share one
DOM — the one `ui/project_ui.js` walks.

The class holds no browser and no timer of its own: it takes the page's
script port and the deadline of the operation it belongs to, and every step
of the flow gets what is left of it.

Two rules hold the flow together.

A read and a change are not the same thing. A read may be asked once more
after the deadline is gone -- it changes nothing, and its answer is what the
caller has to report. A change is not started at all once the deadline is
gone: a click that lands after the deadline is a click nobody asked for.

A step that changes the page is asked once. A step that reports `wait` has
touched nothing — the control it needs is not on the page yet — and asking
again is safe. A step that fails outright is not asked again: it may have
clicked something, and a second click would do it twice.
"""

from __future__ import annotations

import time
from typing import Any

from .js_assets import json_value, render
from .scripts import (
    BrowserAction,
    ScriptRunner,
    as_bool,
    as_int,
    as_mapping,
    as_text,
    left,
    read_budget,
    step_once,
    until_read,
)

__all__ = ["ProjectUi", "js_project_ui"]

#: How long a membership read waits for the page to settle.
MEMBER_WINDOW = 10.0


def js_project_ui(
    step: str,
    name: str = "",
    convo_id: str = "",
    gizmo_id: str = "",
) -> str:
    """One page script for the Project operations, with the step baked in.

    The steps are the flow of one operation — look the project up, create
    it, file a conversation into it — and each of them reads the page's own
    controls. They share one file because they share one DOM: the page's
    list of projects, its new-project dialog, and the chat menu that files
    a conversation into a project.
    """
    return render(
        "project_ui.js",
        __CGU_STEP__=json_value(step),
        __CGU_NAME__=json_value(name),
        __CGU_CONVO_ID__=json_value(convo_id),
        __CGU_GIZMO_ID__=json_value(gizmo_id),
    )


class ProjectUi:
    """The Project operations, through the page's own controls."""

    def __init__(self, run: ScriptRunner, click: BrowserAction | None = None) -> None:
        self._run = run
        # The browser presses the control a step chose. The page finds it
        # and proves whose it is; the browser does the pressing, with its
        # own hit testing.
        self._click = click

    async def ensure_project(self, name: str, deadline: float) -> tuple[str, bool] | None:
        """The id of the project called `name`, created through the UI if needed.

        The lookup is by exact display name in the page's own list of
        projects. A project that is only nearly named is not the one asked
        for, and two projects with that name are ambiguous — neither of them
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
        found, ambiguous, rendered = await self._await_list(name, deadline)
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
        if not await self._create(name, deadline):
            return None
        found, ambiguous = await self._await_name(name, deadline)
        if ambiguous or found is None:
            # The project was created but the page does not show it: the
            # run cannot say which project it made.
            return None
        return found, True

    async def find_project(self, name: str, deadline: float) -> str | None:
        """The id of the project called `name`, if the page's own list holds it.

        A lookup, never a creation: this is what a caller that must not
        change anything asks. `None` means the page does not show a
        project of that name — which includes "the list has not rendered",
        because neither state gives a project to work with.
        """
        found, ambiguous, _ = await self._await_list(name, deadline)
        if ambiguous:
            return None
        return found

    async def verify_membership(self, convo_id: str, name: str, deadline: float) -> bool:
        """Is the conversation in the project called `name`?

        The project is looked up, never created: a run that must not change
        anything may not leave a new project behind. The membership itself
        is read from the page, and only from a page that is actually about
        this conversation and this project — a link the app left behind in
        a sidebar is not proof (issue #72).
        """
        gizmo = await self.find_project(name, deadline)
        if not gizmo:
            return False
        window = min(deadline, time.monotonic() + MEMBER_WINDOW)
        return await self._member(window, convo_id=convo_id, gizmo_id=gizmo)

    async def file_into_project(
        self, convo_id: str, gizmo_id: str, name: str, deadline: float
    ) -> bool:
        """Move the conversation into the project, through the page's own UI.

        The chat's menu, its move-to-project entry, the project in the
        picker — and then the membership is read back. A move that cannot be
        seen is not a move, so the answer is false.

        The membership is read BEFORE the move as well: a conversation that
        is already in the project is not moved again, and a read-back that
        cannot tell our move from a state we found is no proof at all.
        """
        if await self._member_now(deadline, convo_id=convo_id, gizmo_id=gizmo_id):
            return True
        if not await self._step("menu", deadline, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        if not await self._step("move", deadline, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        if not await self._step("pick", deadline, name=name, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        return await self._member(deadline, convo_id=convo_id, gizmo_id=gizmo_id)

    async def _await_list(self, name: str, deadline: float) -> tuple[str | None, bool, bool]:
        """The id of the project called `name`, whether the name is ambiguous,
        and whether the page's own list of projects has rendered.

        The list may still be rendering, so the lookup repeats until the
        deadline — but it always asks at least once. It stops as soon as the
        name is found, the name is ambiguous, or the list has rendered:
        after that the absence of the name is evidence. An ambiguous name
        ends it at once: repeating it would not make two projects with one
        name less ambiguous.
        """

        async def attempt() -> dict[str, Any]:
            return await self._ui("lookup", deadline, True, name=name)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or as_int(data.get("count")) > 1 or bool(data.get("ready"))

        data = await until_read(deadline, attempt, done)
        if data.get("ok"):
            return as_text(data.get("id")), False, True
        return None, as_int(data.get("count")) > 1, bool(data.get("ready"))

    async def _await_name(self, name: str, deadline: float) -> tuple[str | None, bool]:
        """The id of the project called `name`, once the page shows it.

        The wait is for the name itself, not for the list: a list that has
        rendered may still hold what it held before the create, and a
        project that is not there yet is not the one that was made.
        """

        async def attempt() -> dict[str, Any]:
            return await self._ui("lookup", deadline, True, name=name)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or as_int(data.get("count")) > 1

        data = await until_read(deadline, attempt, done)
        if data.get("ok"):
            return as_text(data.get("id")), False
        return None, as_int(data.get("count")) > 1

    async def _create(self, name: str, deadline: float) -> bool:
        """Create the project through the page's own controls.

        Three reads of the page: the new-project control, the name field of
        the dialog it opens, and the dialog's own create control. A control
        that has not appeared yet is waited for; one that fails outright
        ends the creation — a project made any other way would not be one
        this run can vouch for.
        """
        if not await self._step("open_new", deadline, name=name):
            return False
        if not await self._step("name_field", deadline, expect=name, name=name):
            return False
        return await self._step("confirm", deadline, name=name)

    async def _step(
        self, step: str, deadline: float, expect: str | None = None, **cfg: str
    ) -> bool:
        """One step of the project flow.

        A step that may change the page is not started when the deadline is
        gone, and the browser is not asked at all. A step that reports
        `wait` has touched nothing, so it is asked again; a step that fails
        outright is not asked again — it may have clicked something, and a
        second click would do it twice.

        `expect` is the value the step had to put on the page. A step that
        set a value is only successful when the page holds exactly that
        value: a page that rewrote it in its own handler did not take it,
        and the next step must not press Create.
        """

        async def attempt() -> dict[str, Any]:
            data = await self._ui(step, deadline, False, **cfg)
            act = as_mapping(data.get("act"))
            if act is None:
                return data
            # The page found the control and handed it over. The browser
            # presses it, and the step is asked again: what it says now
            # is what the page shows after that press.
            evidence = as_mapping(data.get("evidence")) or {}
            if not await self._press_target(act, evidence, deadline):
                return {"ok": False, "error": "the browser could not press the control"}
            return await self._ui(step, deadline, False, **cfg)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or not data.get("wait")

        data = await step_once(deadline, attempt, done)
        if not data.get("ok"):
            return False
        if expect is None:
            return True
        return as_text(data.get("value")) == expect

    async def _press_target(
        self, act: dict[str, Any], evidence: dict[str, Any], deadline: float
    ) -> bool:
        """Let the browser press the control the page chose.

        The page proved the control's identity; the browser decides whether
        it can be pressed at all. A browser that refuses -- the control is
        gone, covered, or has no size -- says so, and the step fails: a
        press that may have happened is never pressed a second time.

        The proof is checked here as well, not only in the page: a target
        whose identity was not proven is not pressed at all. A mutation
        without a proof of what it mutates is a mutation of the wrong
        object, and the browser cannot undo it.
        """
        if not as_bool(evidence.get("found")) or not as_bool(evidence.get("unique")):
            return False
        selector = as_text(act.get("selector"))
        if not selector or self._click is None:
            return False
        budget = left(deadline)
        if budget <= 0:
            return False
        await self._click(selector, budget)
        return True

    async def _member(self, deadline: float, **cfg: str) -> bool:
        """Is the conversation in the project? Read back from the page.

        A read: it waits for the page to show the membership, and it is
        asked at least once even when the deadline is gone — a read changes
        nothing, and its answer is the one the caller has to report.
        """

        async def attempt() -> dict[str, Any]:
            return await self._ui("member", deadline, True, **cfg)

        data = await until_read(deadline, attempt, lambda d: d.get("member") is True)
        return data.get("member") is True

    async def _member_now(self, deadline: float, **cfg: str) -> bool:
        """The membership as the page shows it right now: one read.

        Used before a move, to know the state the move starts from. A
        single read is enough there: the page is already showing, and a
        wait would only delay the answer the caller needs.
        """

        async def attempt() -> dict[str, Any]:
            return await self._ui("member", deadline, True, **cfg)

        data = await attempt()
        return data.get("member") is True

    async def _ui(
        self, step: str, deadline: float, read: bool = False, /, **cfg: str
    ) -> dict[str, Any]:
        """One step of the project flow, and what the page said about it.

        A read gets the read budget — a moment even when the deadline is
        gone. A change gets what is left of the deadline, and gets nothing
        at all when there is nothing left: the page is not asked to do
        something after the run is over.
        """
        if read:
            timeout = read_budget(deadline)
        else:
            timeout = left(deadline)
            if timeout <= 0:
                return {}
        value = await self._run(js_project_ui(step, **cfg), timeout)
        return as_mapping(value) or {}
