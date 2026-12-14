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
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...domain.enums import CleanupScope
from ...domain.errors import AppError, ErrorKind, Submitted
from ...domain.models import validate_conversation_id
from ...domain.turn import Deadline, convo_drift
from ...infrastructure.projects import ProjectState
from .chrome_use import CLOSE_TIMEOUT, ChromeUse, is_explicit_profile, profile_candidates
from .page import ChromeUsePage, Page
from .profiles import detect_logged_in_profiles
from .project_ui import Creation, Membership

__all__ = [
    "RATE_LIMIT_MSG",
    "RETRY_PAUSE",
    "WEB_CONVO_URL",
    "WEB_NEW_CHAT_URL",
    "WEB_PROJECT_URL",
    "Connected",
    "Conversation",
    "check_reuse_project",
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

#: How long the connect path waits before it opens a candidate again.
RETRY_PAUSE = 3.0


class Conversation:
    """The chat this channel is talking to."""

    def __init__(
        self,
        page: Page,
        project: str = "",
        *,
        on_latch: Callable[[str], None] | None = None,
    ) -> None:
        self.page = page
        self.convo_id: str | None = None
        #: The ChatGPT Project the conversation belongs to.
        self.project = project
        self._on_latch = on_latch

    def latch(self, convo_id: str) -> None:
        """Remember the conversation id."""
        convo_id = validate_conversation_id(convo_id)
        first = self.convo_id is None
        self.convo_id = convo_id
        if first and self._on_latch is not None:
            self._on_latch(convo_id)

    async def current_id(self, timeout: float) -> str | None:
        """The conversation this tab is showing, or `None`.

        `None` is what the page says: this tab shows no conversation. A
        browser that timed out, or a run that was cancelled, is not evidence
        of anything — so those are raised, not swallowed. The Rust reference
        swallows every error here (`current_convo_id` keeps only a value it
        could read); this port keeps the two that are fatal elsewhere too
        (`fatal_eval_error`).
        """
        try:
            found = await self.page.convo_id(timeout)
        except AppError as exc:
            if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
                raise
            return None
        return found or None

    async def verify(self, deadline: Deadline) -> None:
        """Refuse to type into a tab that drifted off the pinned conversation.

        One attempt to steer back is made; a second drift is an error.
        """
        if self.convo_id is None:
            return
        drift = convo_drift(
            self.convo_id, await self.current_id(deadline.remaining("checking the tab"))
        )
        if drift is None:
            return
        await self.reopen_pinned(deadline)
        drift = convo_drift(
            self.convo_id, await self.current_id(deadline.remaining("checking the tab"))
        )
        if drift is not None:
            raise AppError(ErrorKind.error, drift)

    async def reopen_pinned(self, deadline: Deadline) -> None:
        """Get back to the pinned conversation.

        The app's own sidebar link first — nine backend requests instead of
        forty-five — and a real navigation only when that does not work.

        The deadline is the caller's: this never gets more time than the turn
        has left. The Rust reference clamps the budget it is given up to
        ninety seconds (`budget.clamp(20.0, 90.0)`), which lets a reconnect
        outlive the turn that asked for it.
        """
        convo_id = self.convo_id
        if convo_id is None:
            raise AppError(
                ErrorKind.error,
                "lost contact with the ChatGPT tab before this conversation had an id "
                "(the id only exists once the first turn is persisted), so there is "
                "nothing to reconnect to — rerun the command.",
            )
        if await _in_place(
            self.page.open_convo_in_place(
                convo_id, deadline.bounded(20.0, "reopening the conversation")
            )
        ) and await self.wait_composer(deadline, 20):
            return
        url = WEB_CONVO_URL + convo_id
        try:
            await self.page.open(url, deadline.bounded(30.0, "reopening the conversation"))
        except AppError as exc:
            if "driving is gone" not in exc.message:
                raise
            # The session is bound to a tab chrome-use has lost. Closing the
            # ONE tab this run created drops the dead binding; the next open
            # gets a fresh tab. The tabs of another consumer of the same
            # session are not this run's to close, so a run that cannot name
            # its tab closes nothing (issue #101).
            await self.page.close_owned(15.0)
            await self.page.open(url, deadline.bounded(30.0, "reopening the conversation"))
        if not await self.wait_composer(deadline, 30):
            raise AppError(
                ErrorKind.error,
                f"reopened conversation {convo_id} but the composer never appeared",
            )

    async def reopen_fresh(self, deadline: Deadline) -> None:
        """Open a fresh chat — only safe before anything was said."""
        if await _in_place(
            self.page.new_chat_in_place(deadline.bounded(15.0, "opening a fresh chat"))
        ) and await self.wait_composer(deadline, 20):
            return
        await self.page.open(WEB_NEW_CHAT_URL, deadline.bounded(30.0, "opening a fresh chat"))
        if not await self.wait_composer(deadline, 30):
            raise AppError(
                ErrorKind.error,
                "reopened ChatGPT but the composer never appeared",
            )
        if self.project:
            await enter_project(self, self.page, self.project, deadline)

    async def wait_composer(self, deadline: Deadline, tries: int) -> bool:
        """Poll until a composer is on the page.

        A timeout is not "the composer is not ready yet": the browser never
        answered, and the caller has to hear that instead of a quiet "not
        ready". A rate-limit dialog is an error of its own.

        The deadline is the caller's: when it is gone this stops, and it never
        hands the page a fresh budget to keep waiting with.
        """
        for _ in range(tries):
            if deadline.expired():
                return False
            remaining = deadline.bounded(20.0, "waiting for the composer")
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
            if deadline.expired():
                return False
            await asyncio.sleep(1.0)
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
    conversation_id: str | None = None,
    on_latch: Callable[[str], None] | None = None,
    projects: ProjectState | None = None,
    exclusive: bool = False,
    cleanup: CleanupScope = CleanupScope.off,
    diagnostic: Callable[[str], None] | None = None,
) -> Connected:
    """Open ChatGPT in the session's tab and make sure it is usable.

    The profile candidates are the Rust reference's: `relay` (no `--profile`
    flag at all) first, then the profiles that were detected as signed in;
    an explicit `--profile` name means exactly that profile and nothing else.

    The timeout is the budget of the whole call: the reuse of the open tab
    spends it like every other step does, so the connection cannot outlive
    the timeout it was given.

    `conversation_id` pins the session to an existing ChatGPT conversation:
    the tab is moved to it before the first turn, instead of starting fresh.

    `projects` is what the project flow remembers about a creation it could
    not confirm. It is passed in rather than built here, so that the note
    lives in the state directory the whole tool shares.

    `exclusive` says that the session is this run's own: a tab that appears
    in it is this run's, and it may be closed. A session another consumer
    may be using proves neither (issue #101).

    `cleanup` is the policy: when it says the tab may be closed, an open
    that FAILED still closes the tab it created. The caller never got a
    session, so nobody else would close it.
    """
    say = progress or (lambda _message: None)
    chrome = ChromeUse(binary, session, cancelled=cancelled, exclusive=exclusive)
    page = ChromeUsePage(chrome, projects)
    conversation = Conversation(page, project=project, on_latch=on_latch)
    try:
        return await _connect(
            page=page,
            chrome=chrome,
            conversation=conversation,
            profile=profile,
            timeout=timeout,
            project=project,
            conversation_id=conversation_id,
            say=say,
        )
    except BaseException as exc:
        # The open failed, and it may have left a tab behind: the caller
        # never got a session, so there is nobody else to close it. It is
        # closed here, at the boundary that owns it.
        await _discard_failed_open(
            page,
            exc,
            exclusive=exclusive,
            cleanup=cleanup,
            diagnostic=diagnostic,
        )
        raise


async def _connect(
    *,
    page: ChromeUsePage,
    chrome: ChromeUse,
    conversation: Conversation,
    profile: str,
    timeout: float,
    project: str,
    conversation_id: str | None,
    say: Callable[[str], None],
) -> Connected:
    """The connect path itself: reuse the tab that is open, or open one."""
    deadline = Deadline.in_seconds(timeout)
    convo_id = validate_conversation_id(conversation_id) if conversation_id else None

    # Reuse the tab this session already has, if it is a usable ChatGPT page.
    # Navigating instead costs about 45 backend-api requests to re-boot the
    # SPA; the app's own "New chat" costs one. The throttle that has been
    # biting this account counts REQUESTS, not messages.
    #
    # An explicit `--profile` is an instruction about WHICH Chrome to drive,
    # so it wins: the tab this session has open may well belong to another
    # profile, and reusing it would silently ignore the override.
    #
    # Both steps of the reuse spend the caller's budget and not a budget of
    # their own: the in-place switch gets what is left of the deadline, and
    # the composer wait gets what is left after that. A fresh budget here
    # would let the connection outlive the timeout the caller gave it — and
    # return a browser the caller had already given up on.
    if not is_explicit_profile(profile):
        if convo_id:
            if await _in_place(
                page.open_convo_in_place(
                    convo_id, deadline.bounded(20.0, "reopening the conversation")
                )
            ) and await conversation.wait_composer(deadline, 20):
                say(f"reusing the open ChatGPT tab (conversation {convo_id})")
                await check_reuse_project(page, convo_id, project, deadline, say)
                conversation.latch(convo_id)
                return Connected(chrome=chrome, page=page, conversation=conversation)
        elif await _in_place(
            page.new_chat_in_place(deadline.bounded(15.0, "switching to a fresh chat"))
        ) and await conversation.wait_composer(deadline, 20):
            say("reusing the open ChatGPT tab (new chat, no page reload)")
            await enter_project(conversation, page, project, deadline, say)
            return Connected(chrome=chrome, page=page, conversation=conversation)

    candidates = profile_candidates(profile, _signed_in_profiles(profile))
    saw_login = False
    last_failure = ""
    for candidate in candidates:
        label = candidate or "current Chrome (relay)"
        say(f"opening ChatGPT via {label}")
        opened = await _open_candidate(page, conversation, deadline, candidate, convo_id)
        if not opened.ready and not opened.login:
            # Observed twice: opening right after the previous run closed its
            # tab gave a page whose composer never appeared, and an unchanged
            # rerun seconds later worked. So a candidate whose page merely
            # failed to render gets one more try before we move on.
            say("the ChatGPT page never showed its composer; retrying once")
            await page.close_owned(min(15.0, deadline.left()))
            await asyncio.sleep(min(RETRY_PAUSE, deadline.left()))
            opened = await _open_candidate(page, conversation, deadline, candidate, convo_id)
        if opened.ready:
            say(f"using {label}")
            if convo_id:
                await check_reuse_project(page, convo_id, project, deadline, say)
                conversation.latch(convo_id)
            else:
                await enter_project(conversation, page, project, deadline, say)
            return Connected(chrome=chrome, page=page, conversation=conversation)
        await page.close_owned(min(15.0, deadline.left()))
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


async def _discard_failed_open(
    page: Page,
    exc: BaseException,
    *,
    exclusive: bool,
    cleanup: CleanupScope,
    diagnostic: Callable[[str], None] | None,
) -> None:
    """Close what a failed open left behind.

    An open that created a tab and then failed leaves that tab behind, and
    the caller never got a session: nobody else is going to close it. It is
    closed here, with the same close contract every other close uses, and
    only when the policy allows it — a session of the run's own may be
    swept, and a session another consumer may be using may not.

    A cancellation is left alone: the caller asked to stop, and the cleanup
    must not hold the stop up. And a cleanup that fails says so where
    diagnostics belong: it never replaces the failure that brought it here.
    """
    note = diagnostic or (lambda _message: None)
    if not exclusive or cleanup is CleanupScope.off:
        return
    if isinstance(exc, asyncio.CancelledError):
        return
    if isinstance(exc, AppError) and exc.kind is ErrorKind.cancelled:
        return
    try:
        outcome = await page.close(CLOSE_TIMEOUT)
    except Exception as close_exc:
        note(f"cleanup: the tab of the failed open was not closed ({close_exc})")
        return
    note(f"cleanup: the tab of the failed open is {outcome.value}")


async def check_reuse_project(
    page: Page,
    convo_id: str,
    project: str,
    deadline: Deadline,
    say: Callable[[str], None] | None = None,
) -> None:
    """A reused conversation must really be in the project that was asked for.

    A named conversation that has been moved to another project -- or that is
    no longer in the project at all -- would answer a different question
    than the one that was asked, so the run stops before the prompt and
    nothing is sent.

    The conversation is NOT moved back into the project: that is a change
    the caller did not ask for, and it would file a conversation under a
    project it may no longer belong to.
    """
    say = say or (lambda _message: None)
    name = project.strip()
    if not name:
        # No project was asked for, so there is nothing to check.
        return
    state = await page.verify_membership(
        convo_id, name, deadline.bounded(20.0, "checking the project")
    )
    if state is Membership.MEMBER:
        say(f"the conversation is in project {name!r}")
        return
    if state is Membership.NOT_MEMBER:
        raise AppError(
            ErrorKind.error,
            f"the conversation {convo_id} is not in the ChatGPT project {name!r}, so it "
            "would answer a different question than the one that was asked; nothing was "
            "sent. File the conversation into that project first, or run without "
            "--project.",
            submitted=Submitted.no,
        )
    # The page could not say where the conversation lives. That is not the
    # same as the page saying it is elsewhere, and it is not said as if it
    # were: an unknown membership stops the run before the prompt, but the
    # message says what is actually known.
    raise AppError(
        ErrorKind.error,
        f"the page could not tell whether the conversation {convo_id} is in the "
        f"ChatGPT project {name!r}, so nothing was sent: a page that says nothing "
        "is not a page that says no. Check the conversation in the browser, or run "
        "without --project.",
        submitted=Submitted.no,
    )


async def _open_candidate(
    page: Page,
    conversation: Conversation,
    deadline: Deadline,
    profile: str | None,
    conversation_id: str | None = None,
) -> _Open:
    """Open ChatGPT through one profile candidate."""
    convo_id = validate_conversation_id(conversation_id) if conversation_id else None
    target = WEB_CONVO_URL + convo_id if convo_id else WEB_NEW_CHAT_URL
    try:
        await page.open(target, deadline.bounded(30.0, "opening ChatGPT"), profile=profile)
    except AppError as exc:
        if "driving is gone" not in exc.message:
            _raise_for_open_failure(exc)
            return _Open(detail=exc.message)
        # The session is bound to a tab chrome-use has lost. Closing the ONE
        # tab this run created drops the dead binding; the next open gets a
        # fresh tab. A run that cannot name its tab closes nothing: the tabs
        # of another consumer of the same session are not its own (issue
        # #101).
        await page.close_owned(min(15.0, deadline.left()))
        try:
            await page.open(target, deadline.bounded(30.0, "opening ChatGPT"), profile=profile)
        except AppError as again:
            _raise_for_open_failure(again)
            return _Open(detail=again.message)
    if await conversation.wait_composer(deadline, 15):
        return _Open(ready=True)
    if deadline.expired():
        # The budget is spent: a probe on a fresh timeout of its own would keep
        # the call alive past the timeout the caller gave it — and a page that
        # was never ready is not evidence that the profile is signed out.
        raise AppError(
            ErrorKind.timeout,
            f"the connection budget of {deadline.budget:.0f}s is spent before the "
            "ChatGPT page was ready",
        )
    probe = await page.login(deadline.bounded(10.0, "probing the login state"))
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
    """Turn a chrome-use failure into the error it really is.

    A timeout or a cancellation is not a sign that this profile is unusable:
    the browser never answered, or the run was stopped. Swallowing either
    would let the connect path move on to the next candidate — and report
    "no logged-in browser" for a run that was cancelled. The Rust reference
    treats the same two as fatal (`fatal_eval_error`).
    """
    if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
        raise exc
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


def _signed_in_profiles(profile: str) -> tuple[str, ...]:
    """The Chrome profiles that are signed in to ChatGPT.

    Only `--profile auto` asks for them: an explicit profile is an
    instruction, and the relay is the relay. The detection is best-effort and
    never fails the connect — the relay still works without it.
    """
    if profile.strip().lower() != "auto":
        return ()
    try:
        return tuple(detect_logged_in_profiles())
    except OSError:
        # The detection is an extra, never a gate: the relay still works
        # without it.
        return ()


async def enter_project(
    conversation: Conversation,
    page: Page,
    project: str,
    deadline: Deadline,
    say: Callable[[str], None] | None = None,
) -> None:
    """Move into the ChatGPT Project, so the conversation is born inside it.

    A conversation born in the project needs no repair afterwards — but the
    project page has to render, which is not something we control. When it
    does not, the run stops: a conversation born in a plain chat would
    answer a different question than the one that was asked.

    A project that cannot be found or created is a failure: the caller
    asked for a project, and a plain chat would answer a different
    question.
    """
    say = say or (lambda _message: None)
    name = project.strip()
    if not name:
        return
    outcome = await page.ensure_project(name, deadline.bounded(30.0, "resolving the project"))
    if outcome.creation is Creation.UNKNOWN:
        # The creation may have happened and nobody saw it. That is not a
        # project that does not exist, and it is not a reason to make a
        # second one: the run stops and says what it cannot tell.
        raise AppError(
            ErrorKind.error,
            f"the ChatGPT project {name!r} could not be confirmed: {outcome.detail}; "
            "no second project with that name is created, so the conversation "
            "cannot be filed into it",
            submitted=Submitted.no,
        )
    if not outcome.id:
        raise AppError(
            ErrorKind.error,
            f"the ChatGPT project {name!r} could not be found or created through the "
            "ChatGPT UI, so the conversation cannot be filed into it",
            submitted=Submitted.no,
        )
    gizmo = outcome.id
    say(f"using project {name!r}" + (" (created)" if outcome.creation is Creation.CREATED else ""))
    if outcome.detail:
        # The project is there and the run uses it, but something about it
        # could not be written down or read -- the note of a creation, for
        # one. The run says so: the user has to know that the next run
        # will not see what this one saw.
        say(f"warning: {outcome.detail}")
    if not await _open_project_page(page, gizmo, deadline):
        # The conversation is not born in the project, so nothing is sent:
        # a chat outside the project would answer a different question.
        raise AppError(
            ErrorKind.error,
            f"the project page for {name!r} did not load, so the conversation would not "
            "be born inside the project it was asked for; nothing was sent",
            submitted=Submitted.no,
        )


async def _open_project_page(page: Page, gizmo: str, deadline: Deadline) -> bool:
    """Open the project's page, and wait until the SPA has settled INTO it.

    A bare composer check is not enough: `chrome-use open` can return while
    the previous top-level page is still showing its composer, and the next
    turn would then be composed outside the project.
    """
    if not await _in_place(
        page.open_project_in_place(gizmo, deadline.bounded(15.0, "opening the project"))
    ):
        await page.open(
            WEB_PROJECT_URL.format(gizmo_id=gizmo),
            deadline.bounded(30.0, "opening the project"),
        )
    while not deadline.expired():
        if await page.project_ready(gizmo, deadline.bounded(20.0, "checking the project")):
            return True
        await asyncio.sleep(0.5)
    return False


async def _in_place(action: Coroutine[Any, Any, bool]) -> bool:
    """Did an in-place action work?

    A failed action is not an error: the caller falls back to a real
    navigation, which is slower but correct.

    A cancellation and a timeout are not a failed action: the user asked
    for the run to stop, and a browser that never answered must not be
    answered with another navigation. Both are raised, so the caller does
    not start a second browser operation behind the user's back.
    """
    try:
        return bool(await action)
    except AppError as exc:
        if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
            raise
        return False
