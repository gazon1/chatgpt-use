"""The visible chat title: rename the conversation, and read the title back.

Issue #71 put a rename on the page's own controls: the conversation's menu,
its rename entry, the name field, and then the read-back that says whether
the page really shows the new title. The DOM they share is in
`ui/chat_title.js`.

Like `ProjectUi`, the class holds no browser and no timer of its own: it
takes the page's script port and the deadline of the operation it belongs
to.
"""

from __future__ import annotations

from typing import Any

from .js_assets import json_value, render
from .scripts import ScriptRunner, as_mapping, left, until

__all__ = ["ConversationTitleUi", "js_chat_title"]


def js_chat_title(step: str, title: str = "", convo_id: str = "") -> str:
    """One page script for the visible chat title, with the step baked in.

    The steps are the flow of one rename — open the conversation's menu,
    take its rename entry, fill the name field, save it — and then the
    read-back that says whether the page really shows the new title.
    """
    return render(
        "chat_title.js",
        __CGU_STEP__=json_value(step),
        __CGU_TITLE__=json_value(title),
        __CGU_CONVO_ID__=json_value(convo_id),
    )


class ConversationTitleUi:
    """The rename flow of the visible chat title."""

    def __init__(self, run: ScriptRunner) -> None:
        self._run = run

    async def rename(self, title: str, convo_id: str, deadline: float) -> bool:
        """Set the visible title of the chat this tab is showing, and verify it.

        The rename goes through the page's own controls — the conversation's
        menu, its rename entry, the name field — and the title is read back
        afterwards. A rename that cannot be seen is not a rename, so the
        answer is False and the caller has to report it.
        """
        for step in ("menu", "rename", "set", "commit"):
            if not await self._step(step, deadline, title=title, convo_id=convo_id):
                return False
        return await self._read_back(title, convo_id, deadline)

    async def _read_back(self, title: str, convo_id: str, deadline: float) -> bool:
        """Does the page show the new title?"""

        async def read() -> dict[str, Any]:
            return await self._ui("read", deadline, title=title, convo_id=convo_id)

        data = await until(deadline, read, lambda d: d.get("title") == title)
        return data.get("title") == title

    async def _step(self, step: str, deadline: float, **cfg: str) -> bool:
        """Wait for one step of the rename flow to work."""

        async def attempt() -> dict[str, Any]:
            return await self._ui(step, deadline, **cfg)

        data = await until(deadline, attempt, lambda d: bool(d.get("ok")))
        return bool(data.get("ok"))

    async def _ui(self, step: str, deadline: float, **cfg: str) -> dict[str, Any]:
        """One step of the rename flow, and what the page said about it."""
        value = await self._run(js_chat_title(step, **cfg), left(deadline))
        return as_mapping(value) or {}
