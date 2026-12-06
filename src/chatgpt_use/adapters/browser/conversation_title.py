"""The visible chat title: rename the conversation, and read the title back.

Issue #71 put a rename on the page's own controls: the conversation's menu,
its rename entry, the name field, and then the read-back that says whether
the page really shows the new title. The DOM they share is in
`ui/chat_title.js`.

Like `ProjectUi`, the class holds no browser and no timer of its own: it
takes the page's script port and the deadline of the operation it belongs
to. It takes one more port: the one that presses a key. The rename is saved
with a real Enter when the dialog has no save control of its own — a
synthetic key event is not a key press, and a page that ignores an untrusted
keydown would look like it had saved the title while nothing changed.

A read and a change are not the same thing. The read-back may be asked once
more after the deadline is gone — it changes nothing. A step that changes
the page is not started at all once the deadline is gone.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .js_assets import json_value, render
from .scripts import (
    BrowserAction,
    ScriptRunner,
    as_bool,
    as_mapping,
    as_text,
    left,
    read_budget,
    step_once,
    until_read,
)

__all__ = ["ConversationTitleUi", "KeyPresser", "js_chat_title"]

#: Presses a key on the page, through the browser, in a given control.
KeyPresser = Callable[[str, float, str], Awaitable[None]]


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

    def __init__(
        self,
        run: ScriptRunner,
        press: KeyPresser | None = None,
        click: BrowserAction | None = None,
    ) -> None:
        self._run = run
        self._press = press
        # The browser presses the control a step chose: the page finds it
        # and proves whose it is, and the browser does the pressing.
        self._click = click

    async def rename(self, title: str, convo_id: str, deadline: float) -> bool:
        """Set the visible title of the chat this tab is showing, and verify it.

        The rename goes through the page's own controls — the conversation's
        menu, its rename entry, the name field — and the title is read back
        afterwards. A rename that cannot be seen is not a rename, so the
        answer is False and the caller has to report it.
        """
        # The step that sets the title has to show the title that was
        # asked for; the other steps set nothing.
        for step, expect in (("menu", None), ("rename", None), ("set", title)):
            if not await self._step(step, deadline, expect=expect, title=title, convo_id=convo_id):
                return False
        if not await self._commit(title, convo_id, deadline):
            return False
        return await self._read_back(title, convo_id, deadline)

    async def _commit(self, title: str, convo_id: str, deadline: float) -> bool:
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
        data = await self._ui("commit", deadline, title=title, convo_id=convo_id)
        act = as_mapping(data.get("act"))
        if act is not None:
            evidence = as_mapping(data.get("evidence")) or {}
            if not await self._press_target(act, evidence, deadline):
                return False
            data = await self._ui("commit", deadline, title=title, convo_id=convo_id)
        if not data.get("ok"):
            return False
        if not data.get("enter"):
            return True
        # The Enter is a mutation too: the field it goes to has to be
        # proven, not merely named.
        evidence = as_mapping(data.get("evidence")) or {}
        if not as_bool(evidence.get("found")) or not as_bool(evidence.get("unique")):
            return False
        selector = as_text(data.get("selector"))
        if self._press is None or not selector:
            return False
        if left(deadline) <= 0:
            return False
        await self._press("Enter", left(deadline), selector)
        return True

    async def _read_back(self, title: str, convo_id: str, deadline: float) -> bool:
        """Does the page show the new title?

        A read: it waits for the page to catch up, and it is asked at least
        once even when the deadline is gone — a read changes nothing, and
        its answer is the one the caller has to report.
        """

        async def read() -> dict[str, Any]:
            return await self._ui("read", deadline, True, title=title, convo_id=convo_id)

        data = await until_read(deadline, read, lambda d: d.get("title") == title)
        return data.get("title") == title

    async def _step(
        self, step: str, deadline: float, expect: str | None = None, **cfg: str
    ) -> bool:
        """One step of the rename flow.

        A step that may change the page is not started when the deadline is
        gone, and the browser is not asked at all. A step that reports
        `wait` has touched nothing, so it is asked again; a step that fails
        outright is not asked again — it may have clicked something, and a
        second click would do it twice.

        `expect` is the value the step had to put on the page. A step that
        set the title is only successful when the page holds exactly that
        title: a page that rewrote it in its own handler did not take it,
        and the save control must not be pressed.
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

    async def _ui(
        self, step: str, deadline: float, read: bool = False, /, **cfg: str
    ) -> dict[str, Any]:
        """One step of the rename flow, and what the page said about it.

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
        value = await self._run(js_chat_title(step, **cfg), timeout)
        return as_mapping(value) or {}
