"""The visible chat title: rename the conversation, and read the title back.

Issue #71 put a rename on the page's own controls: the conversation's menu,
its rename entry, the name field, and then the read-back that says whether
the page really shows the new title. The DOM they share is in
`ui/chat_title.js`.

Like `ProjectUi`, the class holds no browser and no timer of its own: it
takes the page's script port and the deadline of the operation it belongs
to. It takes one more port: the one that presses a key. The rename is saved
with a real Enter when the dialog has no save control of its own -- a
synthetic key event is not a key press, and a page that ignores an untrusted
keydown would look like it had saved the title while nothing changed.

The machinery of a step -- the probe, the press, the read-back, the cleanup
-- is `ui_steps.py`'s; the steps themselves and the rules of the rename
are this class's. Every public call is ONE operation, with its own id and
its own state on the page: a second rename in the same tab starts from
nothing, and one rename's cleanup does not touch another's state.

A read and a change are not the same thing. The read-back may be asked once
more after the deadline is gone -- it changes nothing. A step that changes
the page is not started at all once the deadline is gone.
"""

from __future__ import annotations

from typing import Any

from .js_assets import json_value, render
from .scripts import (
    MIN_BUDGET,
    BrowserAction,
    ScriptRunner,
    as_mapping,
    as_text,
    left,
    until_read,
)
from .ui_steps import KeyPresser, UiOperation, UiSteps

__all__ = ["ConversationTitleUi", "KeyPresser", "js_chat_title"]


def js_chat_title(
    step: str,
    title: str = "",
    convo_id: str = "",
    operation_id: str = "",
    stale: str = "",
) -> str:
    """One page script for the visible chat title, with the step baked in.

    The steps are the flow of one rename -- open the conversation's menu,
    take its rename entry, fill the name field, save it -- and then the
    read-back that says whether the page really shows the new title.

    The operation's id is baked in as well: the page keeps the state of
    every operation apart, so one rename cannot read -- or take -- what
    another rename left behind.
    """
    return render(
        "chat_title.js",
        __CGU_STEP__=json_value(step),
        __CGU_TITLE__=json_value(title),
        __CGU_CONVO_ID__=json_value(convo_id),
        __CGU_OP_ID__=json_value(operation_id),
        __CGU_STALE__=json_value(stale),
    )


def _render(step: str, operation_id: str, cfg: dict[str, str]) -> str:
    """The page script of one step of the rename flow."""
    return js_chat_title(step, operation_id=operation_id, **cfg)


class ConversationTitleUi(UiSteps):
    """The rename flow of the visible chat title."""

    def __init__(
        self,
        run: ScriptRunner,
        press: KeyPresser | None = None,
        click: BrowserAction | None = None,
    ) -> None:
        super().__init__(run, _render, click=click, press=press)

    async def rename(self, title: str, convo_id: str, deadline: float) -> bool:
        """Set the visible title of the chat this tab is showing, and verify it.

        The rename goes through the page's own controls -- the conversation's
        menu, its rename entry, the name field -- and the title is read back
        afterwards. A rename that cannot be seen is not a rename, so the
        answer is False and the caller has to report it.
        """
        async with self.operation(deadline) as op:
            # The step that sets the title has to show the title that was
            # asked for; the other steps set nothing.
            for step, expect in (("menu", None), ("rename", None), ("set", title)):
                if not await op.run_step(step, expect=expect, title=title, convo_id=convo_id):
                    return False
            if not await self._commit(op, title, convo_id, deadline):
                return False
            return await self._read_back(op, title, convo_id, deadline)

    async def _commit(self, op: UiOperation, title: str, convo_id: str, deadline: float) -> bool:
        """Save the title: the dialog's own save control, or a real Enter.

        The page says which of the two it has. A save control is the
        browser's to press: the page proved it belongs to the rename's own
        dialog, and the browser presses it. The Enter is pressed through
        the browser too, and IN the field the rename opened -- not wherever
        the focus happens to be -- so the page gets a key event it can
        trust, in the field it means. A rename that only looked saved is
        not a rename.

        A press is a change: it is not made once the deadline is gone.
        """
        data = await op.probe("commit", False, title=title, convo_id=convo_id)
        act = as_mapping(data.get("act"))
        if act is not None:
            evidence = as_mapping(data.get("evidence")) or {}
            if not await op.press_target(act, evidence):
                return False
            data = await op.probe("commit", False, title=title, convo_id=convo_id)
        if not data.get("ok"):
            return False
        if not data.get("enter"):
            return True
        # The Enter is a mutation too: the field it goes to has to be
        # proven, not merely named -- and by the same rules as a click.
        evidence = as_mapping(data.get("evidence")) or {}
        selector = as_text(data.get("selector"))
        if op.target_proof({"selector": selector}, evidence) is not None:
            return False
        if op.press is None or not selector:
            return False
        # The budget is measured ONCE and handed to the browser as it is:
        # a budget that is measured twice may be spent in between, and a
        # browser that is asked for less than it can take raises it to the
        # floor -- so the Enter would be pressed after the deadline.
        budget = left(deadline)
        if budget < MIN_BUDGET:
            return False
        await op.press("Enter", budget, selector)
        return True

    async def _read_back(self, op: UiOperation, title: str, convo_id: str, deadline: float) -> bool:
        """Does the page show the new title?

        A read: it waits for the page to catch up, and it is asked at least
        once even when the deadline is gone -- a read changes nothing, and
        its answer is the one the caller has to report.
        """

        async def read() -> dict[str, Any]:
            return await op.probe("read", True, title=title, convo_id=convo_id)

        data = await until_read(deadline, read, lambda d: d.get("title") == title)
        return data.get("title") == title
