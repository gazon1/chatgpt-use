"""The Project UI: look a project up, create it, file a conversation in.

Issue #70 put three operations on the page's own controls: the list of
projects, the new-project dialog, and the chat menu that files a
conversation into a project. They live together here because they share one
DOM — the one `ui/project_ui.js` walks.

The class holds no browser and no timer of its own: it takes the page's
script port and the deadline of the operation it belongs to, and every step
of the flow gets what is left of it.
"""

from __future__ import annotations

from typing import Any

from .js_assets import json_value, render
from .scripts import ScriptRunner, as_int, as_mapping, as_text, left, until

__all__ = ["ProjectUi", "js_project_ui"]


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

    def __init__(self, run: ScriptRunner) -> None:
        self._run = run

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
        """
        found, ambiguous, rendered = await self._lookup(name, deadline)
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
        found, _ambiguous, _rendered = await self._lookup(name, deadline)
        return None if found is None else (found, True)

    async def file_into_project(
        self, convo_id: str, gizmo_id: str, name: str, deadline: float
    ) -> bool:
        """Move the conversation into the project, through the page's own UI.

        The chat's menu, its move-to-project entry, the project in the
        picker — and then the membership is read back. A move that cannot be
        seen is not a move, so the answer is false.
        """
        if not await self._step("menu", deadline, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        if not await self._step("move", deadline, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        if not await self._step("pick", deadline, name=name, convo_id=convo_id, gizmo_id=gizmo_id):
            return False
        return await self._member(deadline, convo_id=convo_id, gizmo_id=gizmo_id)

    async def _lookup(self, name: str, deadline: float) -> tuple[str | None, bool, bool]:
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
            return await self._ui("lookup", deadline, name=name)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or as_int(data.get("count")) > 1 or bool(data.get("ready"))

        data = await until(deadline, attempt, done, once=True)
        if data.get("ok"):
            return as_text(data.get("id")), False, True
        return None, as_int(data.get("count")) > 1, bool(data.get("ready"))

    async def _create(self, name: str, deadline: float) -> bool:
        """Create the project through the page's own controls.

        Three reads of the page: the new-project control, the name field of
        the dialog it opens, and the dialog's own create control. A control
        that does not appear is a failure — a project made any other way
        would not be one this run can vouch for.
        """
        opened = await self._ui("open_new", deadline, name=name)
        if not opened.get("ok"):
            return False
        if not await self._step("name_field", deadline, name=name):
            return False
        return await self._step("confirm", deadline, name=name)

    async def _step(self, step: str, deadline: float, **cfg: str) -> bool:
        """Wait for one step of the project flow to work."""

        async def attempt() -> dict[str, Any]:
            return await self._ui(step, deadline, **cfg)

        data = await until(deadline, attempt, lambda d: bool(d.get("ok")))
        return bool(data.get("ok"))

    async def _member(self, deadline: float, **cfg: str) -> bool:
        """Is the conversation in the project? Read back from the page."""

        async def attempt() -> dict[str, Any]:
            return await self._ui("member", deadline, **cfg)

        data = await until(deadline, attempt, lambda d: d.get("member") is True)
        return data.get("member") is True

    async def _ui(self, step: str, deadline: float, **cfg: str) -> dict[str, Any]:
        """One step of the project flow, and what the page said about it."""
        value = await self._run(js_project_ui(step, **cfg), left(deadline))
        return as_mapping(value) or {}
