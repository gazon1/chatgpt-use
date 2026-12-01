"""The conversation: which chat this channel is talking to, and how to get back
to it.

The pinned conversation id is the channel's memory of where it is. It is
kept in memory only — the browser is the state — and it is what makes a
multi-turn run safe: a reply that answers from a *different* chat is worse
than an error, so every turn checks first that the tab is still showing the
chat the channel pinned.

The rules are the Rust reference's, and they fail closed:

- A turn with no pin yet always goes through: ChatGPT only puts `/c/<id>` in
  the URL once the first turn is persisted (corpus case 1.1).
- A pinned turn that finds another chat gets one attempt to steer back; if
  the steer-back lands somewhere else again, the turn fails with a message
  naming both chats (corpus case 1.3).
- Losing the tab is recoverable: the conversation lives on the server, so the
  channel reopens it and keeps observing — it never resends.

This module also owns the *session*: which browser to drive, which Chrome
profile to open it with, and which ChatGPT Project the conversation is born
in.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...domain.errors import AppError, ErrorKind
from ...domain.turn import convo_drift
from .chrome_use import ChromeUse, is_explicit_profile, profile_candidates
from .page import ChromeUsePage, Page

__all__ = [
    "RATE_LIMIT_MSG",
    "WEB_CONVO_URL",
    "WEB_NEW_CHAT_URL",
    "WEB_PROJECT_URL",
    "Connected",
    "Conversation",
    "connect",
]

#: A fresh chat.
WEB_NEW_CHAT_URL = "https://chatgpt.com/"

#: A pinned conversation.
WEB_CONVO_URL = "https://chatgpt.com/c/"

#: A ChatGPT Project's page.
WEB_PROJECT_URL = "https://chatgpt.com/g/{gizmo_id}/project"

#: What the page says when the account is throttled.
RATE_LIMIT_MSG = (
    "chatgpt.com rate-limited this account ('Too many requests') — the page "
    "surface needs a few minutes of quiet before it will serve again."
)


def _clamp(value: float, low: float, high: float) -> float:
    """The value, inside the bounds."""
    return max(low, min(high, value))


def _remaining(deadline: float) -> float:
    """The seconds left, never below two."""
    return max(2.0, deadline - time.monotonic())


class Conversation:
    """The chat this channel is talking to."""

    def __init__(self, page: Page, project: str = "") -> None:
        self.page = page
        self.convo_id: str | None = None
        #: The ChatGPT Project the conversation belongs to.
        self.project = project
        #: The project to file the conversation into, when the project page
        #: would not render and the conversation had to be born in a plain
        #: chat instead.
        self.pending_project: str | None = None

    def latch(self, convo_id: str) -> None:
        """Remember the conversation id."""
        self.convo_id = convo_id

    async def current_id(self, timeout: float) -> str | None:
        """The conversation this tab is showing, or `None`."""
        try:
            found = await self.page.convo_id(timeout)
        except AppError:
            return None
        return found or None

    async def verify(self, budget: float) -> None:
        """Refuse to type into a tab that drifted off the pinned conversation.

        One attempt to steer back is made; a second drift is an error.
        """
        if self.convo_id is None:
            return
        drift = convo_drift(self.convo_id, await self.current_id(budget))
        if drift is None:
            return
        await self.reopen_pinned(budget)
        drift = convo_drift(self.convo_id, await self.current_id(budget))
        if drift is not None:
            raise AppError(ErrorKind.error, drift)

    async def reopen_pinned(self, budget: float) -> None:
        """Get back to the pinned conversation.

        The app's own sidebar link first — nine backend requests instead of
        forty-five — and a real navigation only when that does not work.
        """
        convo_id = self.convo_id
        if convo_id is None:
            raise AppError(
                ErrorKind.error,
                "lost contact with the ChatGPT tab before this conversation had an id "
                "(the id only exists once the first turn is persisted), so there is "
                "nothing to reconnect to — rerun the command.",
            )
        deadline = time.monotonic() + _clamp(budget, 20.0, 90.0)
        if await self._in_place(
            self.page.open_convo_in_place(convo_id, min(20.0, budget))
        ) and await self.wait_composer(deadline, 20):
            return
        url = WEB_CONVO_URL + convo_id
        try:
            await self.page.open(url, min(30.0, budget))
        except AppError as exc:
            if "driving is gone" not in exc.message:
                raise
            # The session is bound to a tab chrome-use has lost. Closing the
            # session drops the dead binding; the next open gets a fresh tab.
            await self.page.close(15.0)
            await self.page.open(url, min(30.0, budget))
        if not await self.wait_composer(deadline, 30):
            raise AppError(
                ErrorKind.error,
                f"reopened conversation {convo_id} but the composer never appeared",
            )

    async def reopen_fresh(self, budget: float) -> None:
        """Open a fresh chat — only safe before anything was said."""
        deadline = time.monotonic() + _clamp(budget, 20.0, 90.0)
        if await self._in_place(
            self.page.new_chat_in_place(min(15.0, budget))
        ) and await self.wait_composer(deadline, 20):
            return
        await self.page.open(WEB_NEW_CHAT_URL, min(30.0, budget))
        if not await self.wait_composer(deadline, 30):
            raise AppError(
                ErrorKind.error,
                "reopened ChatGPT but the composer never appeared",
            )
        if self.project:
            await enter_project(self, self.page, self.project, deadline)

    async def wait_composer(self, deadline: float, tries: int) -> bool:
        """Poll until a composer is on the page.

        A timeout is not "the composer is not ready yet": the browser never
        answered, and the caller has to hear that instead of a quiet "not
        ready". A rate-limit dialog is an error of its own.
        """
        for _ in range(tries):
            remaining = _clamp(deadline - time.monotonic(), 2.0, 20.0)
            try:
                state = await self.page.composer(remaining)
            except AppError as exc:
                if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
                    raise
                state = None
            if state is not None:
                if state.limited:
                    raise AppError(ErrorKind.rate_limited, RATE_LIMIT_MSG)
                if state.composer:
                    return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(1.0)
        return False

    async def _in_place(self, action: Coroutine[Any, Any, bool]) -> bool:
        """Did an in-place action work?

        A failed action is not an error: the caller falls back to a real
        navigation, which is slower but correct.
        """
        try:
            return bool(await action)
        except AppError:
            return False


@dataclass(frozen=True, slots=True)
class Connected:
    """A live ChatGPT window: the browser, the page and the conversation."""

    chrome: ChromeUse
    page: ChromeUsePage
    conversation: Conversation


@dataclass(frozen=True, slots=True)
class _Open:
    """How one profile candidate fared."""

    ready: bool = False
    login: bool = False
    detail: str = ""


async def connect(
    *,
    binary: Path | str,
    session: str,
    profile: str,
    timeout: float,
    project: str = "",
    progress: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Connected:
    """Open ChatGPT in the session's tab and make sure it is usable.

    The profile candidates are the Rust reference's: `relay` (no `--profile`
    flag at all) first, then the profiles that were detected as signed in;
    an explicit `--profile` name means exactly that profile and nothing else.
    """
    say = progress or (lambda _message: None)
    chrome = ChromeUse(binary, session, cancelled=cancelled)
    page = ChromeUsePage(chrome)
    conversation = Conversation(page, project=project)
    deadline = time.monotonic() + timeout

    # Reuse the tab this session already has, if it is a usable ChatGPT page.
    # Navigating instead costs about 45 backend-api requests to re-boot the
    # SPA; the app's own "New chat" costs one. The throttle that has been
    # biting this account counts REQUESTS, not messages.
    #
    # An explicit `--profile` is an instruction about WHICH Chrome to drive,
    # so it wins: the tab this session has open may well belong to another
    # profile, and reusing it would silently ignore the override.
    if (
        not is_explicit_profile(profile)
        and await _in_place(page.new_chat_in_place(15.0))
        and await conversation.wait_composer(time.monotonic() + 20.0, 20)
    ):
        say("reusing the open ChatGPT tab (new chat, no page reload)")
        await enter_project(conversation, page, project, deadline, say)
        return Connected(chrome=chrome, page=page, conversation=conversation)

    candidates = profile_candidates(profile)
    saw_login = False
    last_failure = ""
    for candidate in candidates:
        label = candidate or "current Chrome (relay)"
        say(f"opening ChatGPT via {label}")
        opened = await _open_candidate(page, conversation, deadline, candidate)
        if not opened.ready and not opened.login:
            # Observed twice: opening right after the previous run closed its
            # tab gave a page whose composer never appeared, and an unchanged
            # rerun seconds later worked. So a candidate whose page merely
            # failed to render gets one more try before we move on.
            say("the ChatGPT page never showed its composer; retrying once")
            await page.close(15.0)
            await asyncio.sleep(3)
            opened = await _open_candidate(page, conversation, deadline, candidate)
        if opened.ready:
            say(f"using {label}")
            await enter_project(conversation, page, project, deadline, say)
            return Connected(chrome=chrome, page=page, conversation=conversation)
        await page.close(15.0)
        if opened.login:
            saw_login = True
        else:
            last_failure = f"{label}: {opened.detail}"

    if saw_login:
        raise AppError(
            ErrorKind.login_required,
            f"no logged-in ChatGPT browser available (tried {len(candidates)} "
            "candidate(s)). Sign in to chatgpt.com in Chrome.",
        )
    raise AppError(
        ErrorKind.session_unavailable,
        f"could not open ChatGPT through chrome-use (tried {len(candidates)} "
        f"candidate(s)). Last failure — {last_failure}\n\n  Check:  chrome-use status",
    )


async def _open_candidate(
    page: Page, conversation: Conversation, deadline: float, profile: str | None
) -> _Open:
    """Open ChatGPT through one profile candidate."""
    try:
        await page.open(WEB_NEW_CHAT_URL, _open_budget(deadline), profile=profile)
    except AppError as exc:
        if "driving is gone" not in exc.message:
            _raise_for_open_failure(exc)
            return _Open(detail=exc.message)
        # The session is bound to a tab chrome-use has lost. Closing the
        # session drops the dead binding; the next open gets a fresh tab.
        await page.close(15.0)
        try:
            await page.open(WEB_NEW_CHAT_URL, _open_budget(deadline), profile=profile)
        except AppError as again:
            _raise_for_open_failure(again)
            return _Open(detail=again.message)
    if await conversation.wait_composer(deadline, 15):
        return _Open(ready=True)
    probe = await page.login(10.0)
    if probe.login:
        return _Open(login=True, detail="the signed-out ChatGPT page")
    return _Open(
        detail=(
            f"the ChatGPT page loaded ({probe.describe()}) but showed no composer. "
            "Most often this Chrome profile is signed out of ChatGPT (the "
            "signed-out page has no composer): open chatgpt.com in it and sign in."
        )
    )


def _raise_for_open_failure(exc: AppError) -> None:
    """Turn a chrome-use failure into the error it really is."""
    message = exc.message
    if "rate-limited" in message or "Too many" in message:
        raise AppError(ErrorKind.rate_limited, RATE_LIMIT_MSG) from exc
    if "session unresponsive" in message or "stuck" in message:
        raise AppError(
            ErrorKind.session_unavailable,
            "the chrome-use session is wedged — every command on that name returns "
            '"session unresponsive". You are still signed in; this is not a login '
            "problem. Use another session name meanwhile: "
            "`chatgpt-use <cmd> --session chatgpt-web-2`",
        ) from exc


def _open_budget(deadline: float) -> float:
    """How long a navigation may take: the rest of the budget, in bounds."""
    return _clamp(deadline - time.monotonic(), 5.0, 30.0)


async def enter_project(
    conversation: Conversation,
    page: Page,
    project: str,
    deadline: float,
    say: Callable[[str], None] | None = None,
) -> None:
    """Move into the ChatGPT Project, so the conversation is born inside it.

    A conversation born in the project needs no repair afterwards — but the
    project page has to render, which is not something we control. When it
    does not, the conversation is filed into the project afterwards instead.
    """
    say = say or (lambda _message: None)
    name = project.strip()
    if not name:
        return
    resolved = await page.ensure_project(name, min(30.0, _remaining(deadline)))
    if resolved is None:
        say(f"warning: project {name!r} unavailable; using a plain chat")
        return
    gizmo, created = resolved
    say(f"using project {name!r}" + (" (created)" if created else ""))
    if await _open_project_page(page, gizmo, deadline):
        return
    say(
        f"warning: the project page didn't load; starting in a plain chat and "
        f"filing the conversation into {name!r} afterwards"
    )
    await page.open(WEB_NEW_CHAT_URL, _open_budget(deadline))
    await conversation.wait_composer(deadline, 15)
    conversation.pending_project = gizmo


async def _open_project_page(page: Page, gizmo: str, deadline: float) -> bool:
    """Open the project's page, and wait until the SPA has settled INTO it.

    A bare composer check is not enough: `chrome-use open` can return while
    the previous top-level page is still showing its composer, and the next
    turn would then be composed outside the project.
    """
    if not await _in_place(page.open_project_in_place(gizmo, min(15.0, _remaining(deadline)))):
        await page.open(WEB_PROJECT_URL.format(gizmo_id=gizmo), _open_budget(deadline))
    while time.monotonic() < deadline:
        if await page.project_ready(gizmo, min(20.0, _remaining(deadline))):
            return True
        await asyncio.sleep(0.5)
    return False


async def _in_place(action: Coroutine[Any, Any, bool]) -> bool:
    """Did an in-place action work? A failed action is not an error."""
    try:
        return bool(await action)
    except AppError:
        return False
