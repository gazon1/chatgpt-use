"""The turn state machine: submit, observe, complete.

This is the heart of the port — the part the old monolith made impossible to
test. It is a small, explicit state machine over three things:

- **the submit.** A prompt is typed, the composer is checked against what
  was typed, and the prompt is submitted with a *ladder* of fallbacks. The
  evidence of a submit is a new user turn in the page that holds the prompt
  that was sent, never an empty composer: an empty composer races React's
  clear and misreads in both directions, and a new turn alone says that
  *something* was submitted, not that it was ours.
- **the observation.** The page is polled until the reply has settled: no
  stop button, no active tool, a NEW assistant turn, and text that stopped
  changing.
- **the completion.** The reply comes from the conversation record when
  there is one, and from the page otherwise.

The submission evidence is typed — `not submitted`, `submitted`, `unknown` —
and an ambiguous submit is never retried, because the prompt may or may not
already be on the server.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from enum import StrEnum
from typing import Any

from ...domain.errors import AppError, ErrorKind, Submitted
from ...domain.reduction import PromptRejectedTooLong, classify_rejection
from ...domain.turn import (
    ComposerState,
    Deadline,
    Observation,
    PageReading,
    PageState,
    ReadingKind,
    RejectionReading,
    SendOptions,
    ServerTurn,
    SubmitFailure,
    SubmitFailureKind,
    UserTurns,
    composer_fingerprint,
    is_transient,
    judge_record,
    prompt_landed,
    reattach_after,
    strip_private_markers,
    unpinned_page_lost,
    user_turn_rose,
)
from .conversation import RATE_LIMIT_MSG, Conversation
from .page import SEND_BUTTON_SELECTOR, Page, upload_step

# The recovery owns its policy, including these bounds: the turn asks for them,
# it does not declare a second copy.
from .recovery import (
    RETRY_BACKOFF,
    ChatLoadRecovery,
)
from .recovery import (
    RETRY_SETTLE as RECOVERY_RETRY_SETTLE,
)
from .recovery import (
    SETTLE_POLL as RECOVERY_SETTLE_POLL,
)
from .scripts import MIN_BUDGET

__all__ = [
    "EXPIRED_DIALOG_WINDOW",
    "EXPIRED_RECOVERY_GRACE",
    "EXPIRED_VERDICT_WINDOW",
    "INSERT_CHUNK_CHARS",
    "POLL_INTERVAL",
    "RECOVERY_RETRY_SETTLE",
    "RECOVERY_SETTLE_POLL",
    "SERVER_CHECK_EVERY",
    "SUBMIT_WINDOWS",
    "TurnRunner",
]

#: How long the text is inserted in one go. A very long prompt in one
#: `insertText` is a big enough single command to be judged unresponsive.
INSERT_CHUNK_CHARS = 1500

#: How often the page is polled while a turn runs.
POLL_INTERVAL = 2.0

#: How often a `resume` re-reads the conversation record.
_AWAIT_POLL = 5.0

#: How often the conversation record is consulted instead of the page
#: (every tenth poll, so roughly every twenty seconds).
SERVER_CHECK_EVERY = 10

#: The windows the submit ladder waits for the submit receipt in: after Enter,
#: after the send button, after the fallback Enter. The Rust reference's.
SUBMIT_WINDOWS = (3.0, 5.0, 5.0)

#: The backoff ladder for a page that is rate-limiting mid-turn.
_RATE_LIMIT_BACKOFF = (20.0, 45.0, 90.0)

#: How long the composer may be busy before the page is reloaded.
_IDLE_WAIT = 10.0

#: How often the composer is checked while waiting for it to be idle.
_IDLE_POLL = 0.5

#: The window an expired turn gets to ask the conversation record for the
#: reply it may already hold.
EXPIRED_VERDICT_WINDOW = 30.0

#: The window an expired turn gets to look for a blocking dialog.
EXPIRED_DIALOG_WINDOW = 10.0

#: The recovery grace of an expired turn: the two windows above, and nothing
#: else. A turn whose budget ran out may still have a reply — the DOM going
#: quiet is an inference, `end_turn` is not — so it is asked once more, with a
#: bound of its own. The grace is part of the contract (`--timeout` says so),
#: not an overrun of the budget: it is at most this many seconds, once.
EXPIRED_RECOVERY_GRACE = EXPIRED_VERDICT_WINDOW + EXPIRED_DIALOG_WINDOW

#: The page is busy and cannot be typed into.
_BUSY_MESSAGE = "the ChatGPT page is still busy generating; the composer cannot be used"

#: The page could not be read, so nothing about it is known.
_UNREADABLE_MESSAGE = (
    "the ChatGPT page could not be read, so there is no way to tell that the "
    "previous turn has finished — nothing was typed, and the message was not sent"
)

#: How many times the composer is emptied before the turn is refused.
_CLEAR_ATTEMPTS = 5

#: How many times the app mention is typed before the turn is refused. The
#: first keystroke often lands while the menu is still hydrating.
_MENTION_ATTEMPTS = 3

#: How long one attempt waits for the mention menu to offer the app.
_MENTION_MENU_WAIT = 2.5

#: How often the mention menu is re-read while it settles.
_MENTION_POLL = 0.25

#: How long the page gets to turn the chosen row into a composer pill.
_MENTION_SETTLE = 0.3

#: How long the composer is given to empty itself before the question "does
#: the composer still hold the message?" is believed: the page may clear it
#: a moment after the turn renders (review, round ten).
_COMPOSER_SETTLE = 0.4

#: How long a cancel waits for the record to confirm the reply stopped.
_STOP_GIVE_UP = 20.0

#: The window one read of the page's rejection text gets. It is read once,
#: right after the submit produced no user turn, and a page that will not
#: answer in this long is not showing a refusal anybody can prove.
_REJECTION_READ = 5.0


def _count(menu: Mapping[str, Any]) -> int:
    """How many mention rows carry the app's own title."""
    value = menu.get("count")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


class _Idle(StrEnum):
    """What the composer was doing while the turn waited for it.

    Three answers, not one: a page that is idle, a page that is generating,
    and a page that could not be read. The third one is not the first one —
    an unreadable page is no evidence that the previous turn finished.
    """

    idle = "idle"
    busy = "busy"
    unreadable = "unreadable"


class _Composer(StrEnum):
    """What the composer says about the message that was sent.

    Three answers, not two. A composer that still holds the message says
    that our press did nothing; a composer that does not hold it says that
    the page took the message out — it may be on the server now. And a
    composer that could not be read says NOTHING: an unreadable composer
    is not a cleared one, and it is not a full one either (review, round
    eleven).
    """

    holds = "holds"
    cleared = "cleared"
    unknown = "unknown"


class _FatalPreparationError(AppError):
    """A preparation failure the turn must not retry.

    Two of them: a page that could not be read, and a page that is still
    generating while the conversation record does not show the turn as
    finished. A retry would either type into a page nobody can read, or
    reload a conversation whose reply may still be running — so the turn
    fails instead of trying again.
    """


class TurnRunner:
    """Send one message and return ChatGPT's completed reply."""

    def __init__(
        self,
        page: Page,
        conversation: Conversation,
        *,
        options: SendOptions | None = None,
        progress: Callable[[str], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        poll_interval: float = POLL_INTERVAL,
        submit_windows: Sequence[float] = SUBMIT_WINDOWS,
        idle_wait: float = _IDLE_WAIT,
        expired_verdict_window: float = EXPIRED_VERDICT_WINDOW,
        expired_dialog_window: float = EXPIRED_DIALOG_WINDOW,
        connector: str | None = None,
        recovery_retry_settle: float = RECOVERY_RETRY_SETTLE,
        recovery_settle_poll: float = RECOVERY_SETTLE_POLL,
        recovery_backoff: float = RETRY_BACKOFF,
    ) -> None:
        self.page = page
        self.conversation = conversation
        self.options = options or SendOptions.one_shot()
        self.progress = progress or (lambda _message: None)
        self.cancelled = cancelled
        self.poll_interval = poll_interval
        #: A ChatGPT app (connector) to @-mention into every message, so its
        #: tools are offered to that turn. `None` mentions nothing.
        self.connector = connector or None
        #: The windows the submit ladder waits for the submit receipt in.
        self.submit_windows = tuple(submit_windows)
        #: How long the composer may be busy before the page is reloaded.
        self.idle_wait = idle_wait
        #: The window an expired turn gets to ask the conversation record.
        self.expired_verdict_window = expired_verdict_window
        #: The window an expired turn gets to look for a blocking dialog.
        self.expired_dialog_window = expired_dialog_window
        #: Whether the prompt reached ChatGPT. Set the moment the submit is
        #: accepted; every later failure is "incomplete", never "not sent".
        self.submitted = False
        #: The page-load recovery. It shares this runner's progress sink and
        #: its bounds, so a recovery is a bounded side step of the turn and
        #: never a turn of its own (corpus section 7). The bounds are the
        #: recovery's own; the turn only forwards them, so there is one policy.
        self.recovery = ChatLoadRecovery(
            page,
            conversation,
            progress=self.progress,
            cancelled=self.cancelled,
            backoff=recovery_backoff,
            retry_settle=recovery_retry_settle,
            settle_poll=recovery_settle_poll,
        )
        #: What the page said back before this turn typed anything. One
        #: snapshot, so the baseline and the next reading are the same kind of
        #: thing — comparing a truncated text against full keys would invent a
        #: refusal that never happened.
        self._rejection_before: RejectionReading | None = None
        #: The hooks that run when the conversation id first appears.
        self._latch_hooks: list[Callable[[str, float], Awaitable[None]]] = []

    def on_latch(self, hook: Callable[[str, float], Awaitable[None]]) -> None:
        """A hook that runs when the conversation id first appears.

        The id appears when ChatGPT has persisted the first turn: that is
        the first moment a new conversation can be named (issue #71). The
        hook runs inside the turn, so it must be quick, and a failure in it
        is the caller's to report.

        The hook is told how much of the turn is left: it runs inside the
        turn's budget, and a hook that opens a budget of its own would
        overrun the turn it is part of.
        """
        self._latch_hooks.append(hook)

    async def _fire_latch(self, convo_id: str, deadline: Deadline) -> None:
        """Run the latch hooks, one after the other, with what is left."""
        for hook in self._latch_hooks:
            await hook(convo_id, deadline.left())

    @property
    def conversation_id(self) -> str | None:
        """The chat this turn landed in, once ChatGPT has an id for it."""
        return self.conversation.convo_id

    async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        """Send `message` and return the reply.

        `budget` is the seconds left for the whole turn; the deadline it
        implies covers filling, submitting and observing alike, and every
        operation is given what is left of it. The Rust reference hands out
        the whole budget again for every operation and floors the remainder
        at two seconds, so a turn can overrun its budget several times over;
        this port does not.

        `images` are uploaded into the composer before any text is typed, so
        a refused upload never sends anything.

        The one exception is the recovery grace of an expired turn: it may ask
        the conversation record once, and probe for a blocking dialog once,
        for at most `EXPIRED_RECOVERY_GRACE` seconds more (`--timeout` says so
        in the CLI contract). A reply that exists must not be reported as a
        timeout — but the grace is bounded, and it is named.
        """
        deadline = Deadline.in_seconds(budget)
        await self.conversation.verify(deadline)
        await self._upload_images(images, deadline)

        # The baselines are read before anything is typed: they say what the
        # page showed before our prompt. A page that cannot be read is not a
        # page with nothing on it — the read fails, and nothing is sent.
        baseline_users = await self._read_baseline(deadline)
        baseline_count = await self._assistant_count(deadline)

        try:
            await self._fill_and_submit(message, baseline_users, deadline)
        except SubmitFailure as failure:
            if failure.kind is SubmitFailureKind.ambiguous:
                # The tab may have gone away between Enter and the receipt. The
                # conversation is on the server, so the turn reattaches to it
                # and keeps observing — the prompt is never sent again (corpus
                # case 3.4).
                recovered = await self._recover_a_lost_tab(
                    failure, message, baseline_users, deadline
                )
                if recovered is None:
                    raise failure.into_error() from None
                baseline_users = recovered
            else:
                # A failure before the prompt was sent is safe to retry once: the
                # tab can vanish between turns, and the conversation itself is
                # still on the server.
                self.progress(f"submit failed: {failure.message}")
                if self._cancel_requested():
                    # A cancel that arrived while the composer was being filled is
                    # not a retryable failure: the user asked to stop, and a retry
                    # would type and send the prompt they wanted to stop.
                    raise AppError(
                        ErrorKind.cancelled,
                        "cancelled before the prompt was sent",
                        submitted=Submitted.no,
                    ) from None
                if self.conversation.convo_id is not None:
                    await self.conversation.reopen_pinned(deadline)
                else:
                    await self.conversation.reopen_fresh(deadline)
                users_now = await self._user_turns(deadline)
                landed = prompt_landed(baseline_users, users_now, message)
                if self.conversation.convo_id is not None and landed is True:
                    self.progress("the message had already been submitted; observing that turn")
                elif landed is None:
                    # The page cannot say whether the message is already
                    # there: a turn it does not name, or a page that does not
                    # name every turn it shows. The typing failed before the
                    # Enter, so nothing of ours was sent -- but the page may
                    # hold a message of another kind, and a second send on a
                    # guess is a second send.
                    raise SubmitFailure(
                        SubmitFailureKind.ambiguous,
                        "the page cannot say whether the message is already there — it "
                        "shows a turn it does not name, or it does not name every turn "
                        "it shows — so the prompt is not sent again on a guess",
                    ).into_error() from None
                else:
                    try:
                        await self._fill_and_submit(message, users_now, deadline)
                    except SubmitFailure as again:
                        raise again.into_error() from None
                    baseline_users = users_now

        # Past this point the prompt is on the server: any failure from here
        # on means an incomplete turn, never "not sent, safe to resend".
        self.submitted = True
        # A reattach makes the pre-crash assistant count meaningless: the
        # reloaded page reflects the server's view. A read that fails here
        # keeps the count we had — the Rust reference's `unwrap_or` — rather
        # than pretending the page has no assistant turns at all.
        try:
            count = await self._assistant_count(deadline, allow_detached=True)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise
            if exc.kind is ErrorKind.timeout:
                # The budget is spent; the reply may still be there.
                return await self._expired_turn(deadline)
            raise
        if count is not None:
            baseline_count = min(baseline_count, count) if baseline_count is not None else count
        return await self._observe(deadline, baseline_count, baseline_users.count)

    # -- the submit ---------------------------------------------------------

    async def _fill_and_submit(
        self, message: str, baseline_users: UserTurns, deadline: Deadline
    ) -> None:
        """Type the message and submit it."""
        try:
            await self._fill_composer(message, deadline)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                # A cancellation is not a recoverable preparation failure: the
                # user asked to stop, and a retry would type and send the
                # prompt they wanted to stop. It is raised as it is, whatever
                # is left of the budget.
                raise
            if isinstance(exc, _FatalPreparationError):
                # A failure that must not be retried: the turn reports it as
                # it is, without reconnecting.
                raise
            if deadline.expired():
                # The turn's budget is spent: reconnecting and typing again
                # would only spend more of it. Nothing was sent, so this is a
                # timeout, not an ambiguous submit.
                if exc.kind is ErrorKind.timeout:
                    raise
                raise AppError(
                    ErrorKind.timeout,
                    f"the turn's {deadline.budget:.0f}s budget is spent, so the "
                    "message was never typed in",
                ) from exc
            raise SubmitFailure(SubmitFailureKind.before_submit, exc.message, exc) from None
        await self._submit(message, baseline_users, deadline)

    async def _recover_a_lost_tab(
        self,
        failure: SubmitFailure,
        message: str,
        baseline_users: UserTurns,
        deadline: Deadline,
    ) -> UserTurns | None:
        """The tab went away between Enter and the receipt: reattach and observe.

        The prompt may or may not be on the server, so it is never sent again
        (corpus case 3.4). The conversation IS on the server, so the turn
        reattaches to it and keeps observing.

        `None` means the failure stands: the turn cannot be reattached to — no
        conversation id yet, or the reattached page does not show the prompt —
        and the prompt's fate is unknown. That is what the caller has to hear,
        so the ambiguous submit is reported as it is.
        """
        if not _is_detached(failure.message) and not (
            failure.cause is not None and _is_detached(failure.cause.message)
        ):
            return None
        if self.conversation.convo_id is None:
            # Nothing to reattach to: the id only exists once the first turn
            # is persisted (corpus case 2.2).
            return None
        self.progress("the ChatGPT tab went away; reattaching to the conversation")
        try:
            await self.conversation.reopen_pinned(deadline)
            users_now = await self._user_turns(deadline)
        except AppError as exc:
            if exc.kind in (ErrorKind.cancelled, ErrorKind.timeout):
                # The recovery is an operation of its own, with its own cancel
                # and its own budget. A cancel that arrives during it — or a
                # budget that runs out during it — is the reason the recovery
                # stopped, not the lost tab: the caller must hear that, and
                # not the detached-tab error it was recovering from.
                #
                # The prompt may or may not be on the server, so the
                # submission stays unknown: nothing may downgrade it.
                raise AppError(
                    exc.kind,
                    exc.message,
                    submitted=Submitted.unknown,
                ) from None
            return None
        rose = user_turn_rose(baseline_users, users_now)
        if rose is not True:
            # Either the prompt is not on the server after all, or the page
            # cannot say: nothing was sent, but the port cannot prove it, and
            # a resend of a prompt that may have landed is not a retry.
            return None
        if prompt_landed(baseline_users, users_now, message) is not True:
            # A turn appeared, and it is not the prompt that was sent (or the
            # page does not say what it holds). The prompt's fate is unknown,
            # and it is never sent again on a guess.
            return None
        return users_now

    async def _fill_composer(self, message: str, deadline: Deadline) -> None:
        """Put the message into the composer, and check that it is all there."""
        idle = await self._wait_idle(deadline)
        if idle is not _Idle.idle:
            if idle is _Idle.unreadable:
                # An unreadable page is not an idle page: there is no evidence
                # that the previous turn has finished, and typing into it is
                # how a prompt gets swallowed.
                raise _FatalPreparationError(ErrorKind.error, _UNREADABLE_MESSAGE)
            if self.conversation.convo_id is None:
                # There is no conversation record to ask, so there is nothing
                # that could confirm the turn is over — and nothing may be
                # reloaded on a guess.
                raise _FatalPreparationError(ErrorKind.error, _BUSY_MESSAGE)
            # The page is stuck mid-generation. Reloading the conversation is
            # only safe when the SERVER says the turn is over: the record is
            # authoritative, and a reload while the reply is still running
            # interrupts it. The Rust reference assumes it and reloads anyway.
            if not await self._server_says_the_turn_is_over(deadline):
                raise _FatalPreparationError(
                    ErrorKind.error,
                    "the ChatGPT page is still busy generating and the conversation "
                    "record does not show the turn as finished, so the conversation "
                    "was NOT reloaded — a reload would interrupt a reply that may "
                    "still be running",
                )
            self.progress(
                "the page is stuck mid-generation; reloading the conversation to free the composer"
            )
            await self.conversation.reopen_pinned(deadline)
            idle = await self._wait_idle(deadline)
            if idle is not _Idle.idle:
                raise _FatalPreparationError(
                    ErrorKind.error,
                    _BUSY_MESSAGE if idle is _Idle.busy else _UNREADABLE_MESSAGE,
                )
        state = await self.page.composer(deadline.remaining("reading the composer"))
        if not state.composer:
            # No composer, and the idle wait did not explain it: the page may
            # be refusing to load this chat, which is recoverable (corpus 7.1
            # through 7.3). The recovery is bounded and never opens a fresh
            # chat; if it fails, the page really is unusable for this turn.
            state = await self._recover_before_typing(deadline) or state
        if not state.composer:
            raise AppError(
                ErrorKind.error,
                "no single visible ChatGPT composer to type into",
            )
        await self.page.click("[data-cgu-composer]", deadline.remaining("clicking the composer"))
        await self._clear_composer(deadline)
        if self.connector:
            # Before the text: the mention menu only offers the app while the
            # composer holds nothing but `@name`.
            await self._attach_connector(self.connector, deadline)
        await self._insert_text(message, deadline)
        await self._check_fingerprint(message, deadline)

    async def _attach_connector(self, name: str, deadline: Deadline) -> None:
        """@-mention the app `name` into this message.

        A custom app's tools are only offered to a message that mentions it, so
        `work` cannot make ChatGPT call anything without this. The menu is
        retried: the first keystroke often lands while the popup is still
        hydrating, and a mention chosen blind is the wrong row.
        """
        seen: Mapping[str, Any] = {}
        for attempt in range(_MENTION_ATTEMPTS):
            if attempt:
                await self._clear_composer(deadline)
                await self.page.click(
                    "[data-cgu-composer]", deadline.remaining("focusing the composer")
                )
            await self.page.type_text(f"@{name}", deadline.remaining("typing the app mention"))
            until = min(
                time.monotonic() + _MENTION_MENU_WAIT,
                deadline.at,
            )
            while True:
                seen = await self.page.mention_menu(
                    name, deadline.remaining("reading the mention menu")
                )
                if _count(seen) == 1 or time.monotonic() >= until:
                    break
                await asyncio.sleep(min(_MENTION_POLL, max(0.0, until - time.monotonic())))
            if _count(seen) == 1:
                break
        if _count(seen) != 1:
            await self._clear_composer(deadline)
            titles = seen.get("titles") or []
            raise _FatalPreparationError(
                ErrorKind.error,
                f"the ChatGPT app {name!r} is not available to this chat (mention menu "
                f"showed {titles}). In ChatGPT, check Settings → Apps that {name!r} is "
                "connected and enabled, and that its server and tunnel are up; then "
                "`chatgpt-use refresh`.",
            )
        rows = seen.get("titles")
        for _ in range(len(rows) if isinstance(rows, list) else 1):
            if seen.get("highlighted") is True:
                break
            await self.page.press("ArrowDown", deadline.remaining("highlighting the app row"))
            seen = await self.page.mention_menu(
                name, deadline.remaining("reading the mention menu")
            )
        if seen.get("highlighted") is not True:
            await self._clear_composer(deadline)
            raise _FatalPreparationError(
                ErrorKind.error,
                f"could not highlight the {name!r} row in the mention menu",
            )
        await self.page.press("Enter", deadline.remaining("choosing the app in the mention menu"))
        await asyncio.sleep(_MENTION_SETTLE)
        pill = await self.page.connector_pill(name, deadline.remaining("checking the app mention"))
        if pill.get("ok") is not True:
            await self._clear_composer(deadline)
            raise _FatalPreparationError(
                ErrorKind.error,
                f"chose {name!r} in the mention menu but no pill for it appeared ({pill})",
            )
        self.progress(f"attached the ChatGPT app {name!r} to this message")

    def _cancelled_before_sending(self) -> AppError:
        """The cancel of a turn that had not sent anything yet.

        Typed `cancelled` with `submitted: no` — the user's own decision, and
        nothing is on the server. Reporting it as a page failure would tell
        them something false about their browser.
        """
        return AppError(
            ErrorKind.cancelled,
            "cancelled before the prompt was sent, while the page was being recovered",
            submitted=Submitted.no,
        )

    async def _recover_before_typing(self, deadline: Deadline) -> ComposerState | None:
        """Get the page back before anything is typed into it.

        Nothing has been sent at this point, so this is the one place a page
        failure is cheap: the recovery may press the limit's Retry, and it may
        reattach to the pinned conversation. It never opens a fresh chat — a
        pinned request belongs to its conversation, and the turn fails instead
        (corpus 1.3, 7.2, 7.3).
        """
        try:
            view = await self.recovery.observe(deadline)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise self._cancelled_before_sending() from None
            raise
        before = view.observation
        if before is Observation.rate_limited:
            # The account is cooling down. That is the caller's path, and one
            # Retry here would only dig deeper (corpus 7.4).
            raise AppError(ErrorKind.rate_limited, RATE_LIMIT_MSG)
        if before is Observation.login_required:
            raise AppError(
                ErrorKind.login_required,
                "the ChatGPT page is signed out, so the conversation cannot be loaded; "
                "sign in to chatgpt.com in Chrome",
            )
        if not is_transient(before):
            return None
        self.progress(f"the page is showing {before.value}; trying to recover it before typing")
        try:
            after = await self.recovery.ensure_ready(deadline, first=view)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise self._cancelled_before_sending() from None
            raise
        if after is not Observation.ready:
            # The ladder is spent and the page still will not load. This is the
            # one thing the caller has to hear — a bare timeout would hide it,
            # and nothing was sent, so it is safe to report as such.
            raise _FatalPreparationError(
                ErrorKind.page_blocked,
                f"the ChatGPT page is still showing {after.value.replace('_', ' ')} "
                "after a bounded recovery (the load limit's own Retry, then a reattach to "
                "the pinned conversation), so the message was not sent. The conversation "
                "is unchanged on the server; rerun the command in a few minutes.",
            )
        return await self.page.composer(deadline.remaining("reading the recovered composer"))

    async def _wait_idle(self, deadline: Deadline) -> _Idle:
        """Wait until the page is not generating anything.

        Three answers, not one: idle, busy, and unreadable. A page that cannot
        be read is not an idle page — it is no evidence that the previous turn
        has finished — so it is never reported as idle.
        """
        until = min(time.monotonic() + self.idle_wait, deadline.at)
        while True:
            reading = await self.page.state(
                deadline.remaining("waiting for the composer to be idle")
            )
            state = _state_of(reading)
            if state is None:
                # Unreadable: keep waiting, but never call it idle.
                if time.monotonic() >= until:
                    return _Idle.unreadable
                await asyncio.sleep(min(_IDLE_POLL, max(0.0, until - time.monotonic())))
                continue
            if not (state.stop or state.tool_active):
                return _Idle.idle
            if time.monotonic() >= until:
                return _Idle.busy
            await asyncio.sleep(min(_IDLE_POLL, max(0.0, until - time.monotonic())))

    async def _clear_composer(self, deadline: Deadline) -> None:
        """Empty the composer — leftover text would be prepended to the message."""
        for _ in range(_CLEAR_ATTEMPTS):
            await self.page.clear_composer(deadline.remaining("emptying the composer"))
            fingerprint = await self.page.fingerprint(deadline.remaining("reading the composer"))
            if fingerprint is not None and fingerprint.n == 0:
                return
            await asyncio.sleep(0.3)
        raise AppError(
            ErrorKind.error,
            "could not empty the ChatGPT composer — leftover text would be prepended "
            "to the message",
        )

    async def _insert_text(self, message: str, deadline: Deadline) -> None:
        """Insert the message, in chunks the editor can take."""
        for start in range(0, len(message), INSERT_CHUNK_CHARS):
            chunk = message[start : start + INSERT_CHUNK_CHARS]
            if not await self.page.insert_text(chunk, deadline.remaining("typing the message")):
                raise AppError(
                    ErrorKind.error,
                    "could not insert text into the ChatGPT composer",
                )

    async def _check_fingerprint(self, message: str, deadline: Deadline) -> None:
        """Check that the composer holds exactly what was typed.

        Fails closed: a probe that errored or returned no count is not a
        pass, or the one check that catches a truncated, polluted or scrambled
        prompt would be skipped exactly when the page has changed under us.
        """
        want_n, want_h = composer_fingerprint(message)
        try:
            got = await self.page.fingerprint(deadline.remaining("reading the composer"))
        except AppError as exc:
            if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
                # The browser did not answer, or the run was stopped: that is
                # not evidence about the composer, and it must not be dressed
                # up as one.
                raise
            got = None
        if got is None:
            raise AppError(
                ErrorKind.error,
                "could not read the composer back to check it (no reply) — refusing to "
                "submit a prompt that was not verified",
            )
        if got.n != want_n:
            raise AppError(
                ErrorKind.error,
                f"composer content doesn't match the message to send ({got.n} "
                f"non-whitespace chars present, {want_n} expected) — refusing to "
                "submit a truncated or polluted prompt",
            )
        if got.h != want_h:
            raise AppError(
                ErrorKind.error,
                f"composer holds the right number of characters ({got.n}) but not in "
                f"the right order (fingerprint {got.h:#x}, expected {want_h:#x}) — "
                "refusing to submit a scrambled prompt",
            )

    async def _composer_observation(self, message: str, deadline: Deadline) -> _Composer:
        """What does the composer say about the message that was sent?

        The receipt of a submit is a correlation: the turn that appeared
        holds the message, but the page cannot say that OUR press put it
        there. The composer can say something the turn cannot: a press that
        sent the message took it out of the composer, and a composer that
        still holds the very message says that the press did nothing — so
        the turn that appeared is somebody else's (review, round ten).

        The page may empty the composer a moment after the turn renders, so
        the question is asked twice before it is believed.

        The answer has three values, and the third one is not the first:
        a composer that could not be read — or a deadline that ran out
        before it could be read — says NOTHING about the prompt. It is not
        a cleared composer, and it is not evidence that our press did
        anything: a failed read must never be dressed up as a receipt
        (review, round eleven).

        And a composer that holds something ELSE is not a cleared one
        either: the text changed, and the observation cannot say that our
        press took our message out of it. Only an EMPTY composer says that
        the page took the message, and only our own message, unchanged,
        says that the press did nothing (review, round twelve).
        """
        want_n, want_h = composer_fingerprint(message)
        for attempt in range(2):
            try:
                got = await self.page.fingerprint(deadline.remaining("reading the composer"))
            except AppError as exc:
                if exc.kind is ErrorKind.cancelled:
                    # The user asked to stop: that is not an observation
                    # about the composer, and it must not become one.
                    raise
                # The page did not answer, or the deadline ran out: the
                # composer says nothing.
                return _Composer.unknown
            if got is None:
                return _Composer.unknown
            ours = got.n == want_n and got.h == want_h
            if ours:
                # The composer still holds OUR message: the press did
                # nothing, and the wait below asks the page once more.
                pass
            elif got.n == 0:
                # The composer is EMPTY: the page took the message out of
                # it. This is the one reading that says the submit landed.
                return _Composer.cleared
            else:
                # The composer holds something else: our message was
                # CHANGED, not taken. The observation cannot say that our
                # press put the turn there, so it says nothing (review,
                # round twelve).
                return _Composer.unknown
            if attempt == 0:
                # The page may empty the composer a moment after the turn
                # renders, so the question is asked twice -- but the wait
                # is bounded by the deadline, and a deadline that is gone
                # leaves the answer unknown (review, round eleven).
                left = deadline.left()
                if left <= 0:
                    return _Composer.unknown
                await asyncio.sleep(min(_COMPOSER_SETTLE, left))
        return _Composer.holds

    async def _submit(self, message: str, baseline_users: UserTurns, deadline: Deadline) -> None:
        """Submit the prompt, with the fallback ladder.

        The send button is never skipped: it is *naturally inert* once the
        submit landed, because the button then becomes the stop button.

        Once Enter has been pressed the prompt may be on the server, so every
        failure from here on is an *ambiguous* submit — whatever went wrong,
        and whatever kind of exception it was. Only the submit step may say
        "unknown"; nothing later may downgrade that.

        A deadline that ran out *before* Enter is a timeout, not an ambiguous
        submit: nothing was sent, and the caller may send it again.

        The submission state has three steps, and only the first may say
        "not sent":

        * before the press — `submitted: no`: nothing was dispatched;
        * while the press runs — `submitted: unknown`: its `chrome-use`
          child may have delivered Enter to Chrome before it was killed;
        * after the press — `submitted: unknown`, until a receipt says yes.
        """
        # A deadline that ran out before Enter is a timeout, not an
        # ambiguous submit: nothing was sent, and the caller may send it
        # again. The budget is asked for before the try on purpose, so that
        # an expired deadline is a timeout and not an ambiguous submit
        # below.
        deadline.remaining("submitting the message")
        # What the page already said, read before Enter: a refusal can only
        # appear after it, so a phrase that was there beforehand is a previous
        # turn's and must not reduce this one (corpus case 8.2).
        self._rejection_before = await self._rejection_reading(deadline)
        # The budget of the press is measured again, right before the press:
        # the rejection read took time, and a press that is handed a stale
        # budget may land after the deadline of the turn -- and it may send
        # a paid prompt after the caller's budget is gone. The browser
        # adapter raises every budget below its floor to that floor, so a
        # press is not started below the floor at all (review, round
        # eleven).
        budget = deadline.remaining("pressing Enter")
        if budget < MIN_BUDGET:
            raise AppError(
                ErrorKind.timeout,
                "the turn's budget is nearly spent, so the message is not sent",
                submitted=Submitted.no,
            )
        try:
            await self.page.press("Enter", budget)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                # The press ran: its child may have delivered Enter to Chrome
                # before it was killed, so the prompt may be on the server.
                # A cancel here is `unknown`, never "not sent" — only a
                # cancel *before* the press may say that (issue #43). The
                # user's stop is still what the caller hears (corpus case
                # 8.4 keeps cancellation out of every retry path).
                raise AppError(exc.kind, exc.message, submitted=Submitted.unknown) from None
            raise SubmitFailure(SubmitFailureKind.ambiguous, exc.message, exc) from None
        except Exception as exc:
            raise SubmitFailure(
                SubmitFailureKind.ambiguous,
                f"{type(exc).__name__}: {exc}",
            ) from None
        # Past the Enter the prompt may be on the server, so a cancel keeps
        # `unknown`: the user asked to stop, but the prompt may already have
        # landed, and nothing may say it did not (issue #43).
        try:
            await self._ladder(message, baseline_users, deadline)
        except SubmitFailure:
            raise
        except PromptRejectedTooLong:
            # A visible refusal is not an ambiguous submit: ChatGPT said the
            # message never reached a conversation, and the caller may send
            # less of it. It has to survive this classification intact or the
            # retry policy cannot tell a refusal from a lost tab (#33).
            raise
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise AppError(exc.kind, exc.message, submitted=Submitted.unknown) from None
            raise SubmitFailure(SubmitFailureKind.ambiguous, exc.message, exc) from None
        except Exception as exc:
            raise SubmitFailure(
                SubmitFailureKind.ambiguous,
                f"{type(exc).__name__}: {exc}",
            ) from None

    async def _ladder(self, message: str, baseline_users: UserTurns, deadline: Deadline) -> None:
        """The fallbacks, once Enter has been pressed.

        Each rung is taken only on *positive* evidence that the prompt has
        not landed: a page that could not be read is no evidence at all, and
        it stops the ladder. The prompt may already be on the server, and a
        second submit would post the same paid prompt twice (corpus case
        3.3).

        A visible "the message you submitted was too long" is the *other*
        kind of evidence: ChatGPT refused the message, so no rung is worth
        taking and the refusal is raised as it is (issue #33).
        """
        first, second, third = self.submit_windows
        if await self._await_user_turn(message, baseline_users, first, deadline):
            return
        # No user turn, but the page may be saying WHY: an explicit refusal is
        # evidence about this attempt, and it is the one thing that makes the
        # remaining rungs pointless — ChatGPT will refuse them too. Asking
        # again from a fresh composer could not help; less context could
        # (issue #33).
        rejected = await self._rejection(deadline)
        if rejected is not None:
            raise rejected
        # The composer says whether our press did anything. A composer that
        # still holds the message says that the press did NOT send it: the
        # next rung sends the very same text, and nothing is on the server
        # yet. A composer that does not hold it says that the page took the
        # message -- the prompt may be on its way, and a rung that sends
        # again would post it twice. Waiting is allowed; sending is not
        # (review, round ten).
        #
        # A composer that could not be read says nothing, and nothing is
        # not a yes: the rung is not taken on it. The page may have sent the
        # prompt already, and a second send is a second paid prompt
        # (review, round eleven).
        if await self._composer_observation(message, deadline) is _Composer.holds:
            await self._ignore(
                self.page.click(SEND_BUTTON_SELECTOR, deadline.remaining("clicking send"))
            )
        if await self._await_user_turn(message, baseline_users, second, deadline):
            return
        if await self._composer_observation(message, deadline) is _Composer.holds:
            await self._ignore(self.page.dispatch_enter(deadline.remaining("pressing enter")))
        if await self._await_user_turn(message, baseline_users, third, deadline):
            return
        rejected = await self._rejection(deadline)
        if rejected is not None:
            raise rejected
        raise SubmitFailure(
            SubmitFailureKind.ambiguous,
            "the submit could not be confirmed: no user turn holding it appeared "
            "after pressing Enter, clicking the send button, and dispatching "
            "fallback Enter. The composer may be disabled (rate limit, expired "
            "session) or the page layout changed.",
        )

    async def _await_user_turn(
        self, message: str, baseline: UserTurns, within: float, deadline: Deadline
    ) -> bool:
        """Did the prompt land within `within` seconds?

        True when the prompt that was sent is on the page. False when the page
        answered and no turn holds it — the prompt has not landed, and the
        ladder may take its next rung. A page that could not be read is not
        an answer: the ladder stops there, because the prompt may already be
        on the server. A page that shows a new turn but does not say what the
        turn holds is not an answer either: it may be our prompt, and it may
        not be, so the submit is reported as unknown and never repeated.

        A snapshot that does not name every turn it shows is not an answer
        either, in the direction that matters: the turn that appeared may
        not have rendered yet, so "no new turn" is not evidence that the
        Enter did nothing. Nor is an EMPTY snapshot an answer: a page that
        rerenders its transcript shows nothing for a moment, and "nothing
        is shown" is not "nothing was sent". The ladder asks the composer
        in both cases: a composer that still holds the message says that our
        press did nothing, and only then may the next rung send it (review,
        rounds nine and ten).
        """
        # What the LAST snapshot said: the freshest evidence is the one that
        # counts. "none" is the only answer that lets the ladder take its
        # next rung -- a page that cannot say stops it.
        last = "none"
        until = min(time.monotonic() + within, deadline.at)
        while True:
            try:
                now = await self._user_turns(deadline)
            except AppError as exc:
                if exc.kind is ErrorKind.cancelled:
                    # The user asked to stop. Nothing may run next, and the
                    # outcome is not "unknown" for them to retry — it is the
                    # cancellation they asked for.
                    raise
                raise SubmitFailure(
                    SubmitFailureKind.ambiguous,
                    "the page stopped answering after Enter was pressed, so the submit "
                    "could not be confirmed — the prompt may already be on the server",
                    exc,
                ) from None
            rose = user_turn_rose(baseline, now)
            if rose is True:
                landed = prompt_landed(baseline, now, message)
                if landed is True:
                    # The receipt is a CORRELATION: the turn that appeared
                    # holds the message that was sent, but the page cannot
                    # say that OUR press put it there -- a message typed by
                    # hand in the same tab looks exactly the same. The
                    # composer can say something the turn cannot: a press
                    # that sent the message took it out of the composer. A
                    # composer that still holds our text says that our
                    # press did nothing, and the turn that appeared is
                    # somebody else's (review, round ten).
                    #
                    # A composer that could not be read says nothing at
                    # all, and it is not a cleared one: the turn cannot be
                    # attributed to our press, and the submit is unknown
                    # (review, round eleven).
                    seen = await self._composer_observation(message, deadline)
                    if seen is _Composer.holds:
                        raise SubmitFailure(
                            SubmitFailureKind.ambiguous,
                            "a turn with the message that was sent appeared, but the "
                            "composer still holds that message -- our press did not "
                            "submit it, so the turn is not ours and the submit cannot "
                            "be confirmed",
                        )
                    if seen is _Composer.unknown:
                        raise SubmitFailure(
                            SubmitFailureKind.ambiguous,
                            "a turn with the message that was sent appeared, but the "
                            "composer could not be read, or it does not hold that "
                            "message any more, so the page cannot say that our press "
                            "put it there -- the submit cannot be confirmed",
                        )
                    return True
                if landed is None:
                    raise SubmitFailure(
                        SubmitFailureKind.ambiguous,
                        "a new user turn appeared, but the page does not show what "
                        "it says, so the submit cannot be confirmed — the prompt may "
                        "already be on the server",
                    )
                # The turn that appeared is not the prompt that was sent.
                # The prompt may be there all the same -- the page may show
                # it in its own way -- so the ladder does not send again.
                last = "foreign"
            elif rose is None:
                # The page does not name every turn it shows: it cannot say
                # whether the turn that holds our prompt has rendered.
                last = "incomplete"
            else:
                # A complete snapshot that names every turn it shows, and
                # holds no turn that was not there before.
                last = "none"
            if time.monotonic() >= until:
                break
            await asyncio.sleep(0.3)
        if last == "foreign":
            raise SubmitFailure(
                SubmitFailureKind.ambiguous,
                "a turn appeared that does not hold the message that was sent, so the "
                "submit cannot be confirmed — the prompt is not sent again on a guess",
            )
        # The page says that no turn appeared, or it cannot say: the ladder
        # asks the composer whether our press did anything, and only a
        # composer that still holds the message allows the next rung.
        return False

    async def _ignore(self, action: Awaitable[object]) -> None:
        """Do something whose failure does not matter — except a cancellation.

        These run inside the submit ladder, after Enter. A click that fails is
        worth continuing past; a run the user stopped is not, and continuing
        can send the prompt a second time (PR #48 review, round seven).
        """
        try:
            await action
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise
        except Exception:  # noqa: S110 - an ignored fallback, by design
            pass

    # -- the observation ----------------------------------------------------

    async def _observe(
        self, deadline: Deadline, baseline_count: int | None, baseline_users: int
    ) -> str:
        """Watch the page until the reply has settled."""
        stable_needed = max(1, self.options.stable_needed)
        idle_limit = max(1, self.options.idle_limit)
        last_atext = ""
        idle_count = 0
        prev_stable = ""
        stable_polls = 0
        lost_polls = 0
        unpinned_dips = 0
        polls = 0
        limited_waits = 0
        started = time.monotonic()
        last_beat = 0.0
        self.progress("[   0.0s] submitted; waiting for reply")

        while True:
            if deadline.expired():
                return await self._expired_turn(deadline)

            await self._nap(self.poll_interval)
            if self._cancel_requested():
                return await self._stop_generation(deadline)
            if deadline.expired():
                # The nap used up the last of the budget. The reply may still
                # be there, so ask the server before giving up on it.
                return await self._expired_turn(deadline)

            try:
                read = await self.page.state(deadline.left())
            except AppError as exc:
                if exc.kind is ErrorKind.timeout and deadline.expired():
                    # The budget ran out between the check above and the
                    # probe: this is the turn running out of time, not a
                    # broken page.
                    return await self._expired_turn(deadline)
                raise
            if read.kind is ReadingKind.detached:
                # The tab this run was driving is gone. The conversation and
                # the generation it was running live on the server: reattach to
                # it and keep observing. The prompt is never sent again
                # (corpus cases 2.1 and 5.3).
                if self.conversation.convo_id is None:
                    raise AppError(
                        ErrorKind.error,
                        "the ChatGPT tab this run was driving is gone, and this "
                        "conversation has no id yet (the id only exists once the "
                        "first turn is persisted), so there is nothing to reattach "
                        "to — the reply may still have completed in your browser; "
                        "rerun the command.",
                    )
                lost_polls += 1
                if reattach_after(lost_polls):
                    await self._reattach(deadline)
                    lost_polls = 0
                continue
            state = _state_of(read)
            seen_convo = state.convo or None if state is not None else None
            users_now = state.user_count if state is not None else None

            if self.conversation.convo_id is None and seen_convo is not None:
                self.progress(f"pinned to conversation {seen_convo}")
                self.conversation.latch(seen_convo)
                await self._fire_latch(seen_convo, deadline)
                lost_polls = 0
            elif (
                self.conversation.convo_id is not None and seen_convo == self.conversation.convo_id
            ):
                lost_polls = 0
            elif self.conversation.convo_id is not None:
                # Pinned, but the page is showing something else (or nothing).
                # The generation is still running server-side; only our view of
                # it was lost.
                lost_polls += 1
                if reattach_after(lost_polls):
                    await self._reattach(deadline)
                    lost_polls = 0
                continue

            lost, unpinned_dips = unpinned_page_lost(
                self.conversation.convo_id is not None,
                users_now,
                baseline_users,
                unpinned_dips,
            )
            if lost:
                raise AppError(
                    ErrorKind.error,
                    "the ChatGPT page was replaced while the first turn was still "
                    "running, and ChatGPT does not put a conversation id in the URL "
                    "until that turn finishes — so there is no conversation to "
                    "reattach to. The reply may still have completed in your "
                    "browser; rerun the command.",
                )
            if unpinned_dips > 0:
                continue

            if state is None:
                # An unreadable poll is skipped.
                continue

            if state.limited:
                limited_waits += 1
                backoff = _RATE_LIMIT_BACKOFF[min(limited_waits, len(_RATE_LIMIT_BACKOFF)) - 1]
                if time.monotonic() + backoff >= deadline.at:
                    raise AppError(
                        ErrorKind.rate_limited,
                        f"{RATE_LIMIT_MSG} The prompt was already submitted; check the "
                        "conversation or retry in a few minutes.",
                    )
                self.progress(
                    f"[{time.monotonic() - started:5.0f}s] rate-limited by the page; "
                    f"waiting {backoff:.0f}s (attempt {limited_waits}) — the reply may "
                    "still be arriving server-side"
                )
                await self._ignore(
                    self.page.dismiss_dialog(deadline.remaining("dismissing the dialog"))
                )
                await self._nap(backoff)
                text = await self._server_verdict(min(30.0, deadline.left()))
                if text is not None and text.strip():
                    self.progress(
                        "the turn completed despite the throttle; taking it from the record"
                    )
                    return await self._finish(text, deadline)
                continue

            atext = state.atext
            polls += 1
            if polls % SERVER_CHECK_EVERY == 0 and self.conversation.convo_id is not None:
                text = await self._server_verdict(min(30.0, deadline.left()))
                if text is not None and text.strip():
                    self.progress(
                        f"[{time.monotonic() - started:5.0f}s] server reports the turn "
                        "closed; taking the reply from the conversation record"
                    )
                    return await self._finish(text, deadline)

            elapsed = time.monotonic() - started
            if elapsed >= last_beat + 5.0:
                last_beat = elapsed
                phase = (
                    "running a tool"
                    if state.tool_active
                    else "generating"
                    if state.stop
                    else "waiting for reply"
                )
                self.progress(
                    f"[{elapsed:5.0f}s] {phase} (msgs={state.assistant_count}, len={len(atext)})"
                )

            if atext:
                last_atext = atext

            if state.stop or state.tool_active:
                # Streaming, or a connector tool call is mid-flight. The server
                # check above is what recovers a tab left stuck on a turn that
                # finished server-side (corpus 7.5): the reply comes from the
                # record, and the tab is not reloaded on a hunch (7.6).
                idle_count = 0
                stable_polls = 0
                continue

            # Require a NEW assistant turn, not merely "some assistant message
            # exists": otherwise the PREVIOUS turn's text is scraped as this
            # turn's answer (corpus case 4.1). A baseline that could not be
            # read proves nothing, so the DOM is not trusted for the reply
            # then — the conversation record is.
            if baseline_count is not None and state.assistant_count > baseline_count:
                if atext and atext == prev_stable:
                    stable_polls += 1
                    if stable_polls >= stable_needed:
                        break
                else:
                    prev_stable = atext
                    stable_polls = 0
                idle_count += 1
                if idle_count >= idle_limit:
                    break

        # The DOM has settled. Prefer the SERVER's copy of the reply anyway.
        text = await self._server_verdict(min(30.0, deadline.left()))
        if text is not None and text.strip():
            return await self._finish(text, deadline)
        scraped = ""
        try:
            scraped = await self.page.last_assistant(deadline.left())
        except AppError:
            scraped = ""
        return await self._finish(scraped or last_atext, deadline)

    async def _reattach(self, deadline: Deadline) -> None:
        """Get the pinned conversation back into view mid-turn.

        The page lost its view of a generation that is still running
        server-side, so the view is what is recovered — never the prompt
        (corpus 2.1, 5.3, 7.7). The load limit gets its Retry first, because a
        page refusing to render this chat needs no navigation at all if that
        works; the reattach is the fallback, and it is the pinned one
        (corpus 7.1 through 7.3).
        """
        try:
            view = await self.recovery.observe(deadline)
            if view.observation is Observation.chat_loading:
                # A cancel during this recovery is the user's own; the turn reports
                # it, so it is not swallowed into "the page would not load".
                # The reading just taken is handed on: the ladder decides from
                # it, so the page is not observed twice for one decision.
                await self.recovery.ensure_ready(deadline, first=view)
                return
            await self.conversation.reopen_pinned(deadline)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise self._cancelled_after_sending() from None
            raise

    def _cancelled_after_sending(self) -> AppError:
        """The cancel of a turn whose prompt had already been sent.

        The flag follows the turn's own evidence and nothing else: a prompt
        that reached ChatGPT stays sent, whatever the recovery was doing when
        the user cancelled. Reporting that as "not sent" is exactly what would
        let a caller send the same prompt a second time.
        """
        return AppError(
            ErrorKind.cancelled,
            "cancelled while the ChatGPT page was being recovered; the prompt had "
            "already been sent",
            submitted=Submitted.yes if self.submitted else Submitted.no,
        )

    async def _expired_turn(self, deadline: Deadline) -> str:
        """The turn ran out of time: ask the server, then say what is in the way.

        Before giving up, ask the server. The DOM going quiet is an inference;
        `end_turn` is not. An expired turn therefore gets a RECOVERY GRACE of
        its own — at most `EXPIRED_RECOVERY_GRACE` seconds, once: the
        conversation record is asked with `expired_verdict_window` seconds, and
        a blocking dialog is probed with `expired_dialog_window` seconds. The
        turn's budget is spent, but a reply that exists must not be reported as
        a timeout. The grace is bounded and named — it is part of the CLI
        contract, not an overrun of the budget.
        """
        text = await self._server_verdict(self.expired_verdict_window)
        if text is not None and text.strip():
            self.progress(
                "the page stopped updating, but the server says this turn finished "
                "— taking the reply from the conversation record"
            )
            return await self._finish(text, deadline)
        dialog = await self._blocking_dialog()
        if dialog:
            raise AppError(
                ErrorKind.page_blocked,
                f"the reply did not complete after {deadline.budget:.0f}s and ChatGPT "
                f"is showing a dialog: {dialog!r}",
            )
        raise AppError(
            ErrorKind.incomplete,
            f"timed out after {deadline.budget:.0f}s waiting for ChatGPT to complete the reply",
        )

    async def _stop_generation(self, deadline: Deadline) -> str:
        """Honour a cancel mid-turn: press stop, and report `cancelled` only
        once the conversation record confirms the reply stopped.

        The stop button acts on whatever is generating in the tab, so it is
        pressed only while the tab provably shows OUR pinned conversation: the
        pinned id and the tab's id must be the same one. A conversation that
        has no id yet cannot be proven to be ours — ChatGPT only puts
        `/c/<id>` in the URL once the first turn is persisted — and neither
        can a tab that drifted off the pinned chat. In those cases the stop
        button is left alone (pressing it could stop somebody else's reply)
        and the cancel is reported as `cancel_requested`: the reply may still
        be generating.

        A tab that could not be read at all (the browser timed out, or the
        run was cancelled) is in the same place: the stop button is not ours
        to press, and the reason is in the message.

        The Rust reference pressed stop in the first case as well; this port
        does not, because the stop button is not ours to press.
        """
        self.progress("cancel requested; stopping this conversation's reply")
        give_up = time.monotonic() + _STOP_GIVE_UP
        while True:
            pinned = self.conversation.convo_id
            try:
                current = await self.conversation.current_id(10.0)
            except AppError as exc:
                if exc.kind not in (ErrorKind.timeout, ErrorKind.cancelled):
                    raise
                raise AppError(
                    ErrorKind.cancel_requested,
                    f"cancel requested, but the tab's conversation could not be read "
                    f"({exc.message}) — the stop button was not pressed, because "
                    "pressing it could stop somebody else's reply. The reply may "
                    "still be generating.",
                    submitted=Submitted.yes,
                ) from exc
            if pinned is None:
                raise AppError(
                    ErrorKind.cancel_requested,
                    "cancel requested before this conversation had an id, so the tab "
                    "could not be proven to be showing this conversation and the stop "
                    "button was not pressed; the reply may still be generating",
                    submitted=Submitted.yes,
                )
            if current != pinned:
                raise AppError(
                    ErrorKind.cancel_requested,
                    f"cancel requested, but the tab is no longer showing conversation "
                    f"{pinned}, so the stop button was not pressed — pressing it could "
                    "stop somebody else's reply. The reply may still be generating.",
                    submitted=Submitted.yes,
                )
            await self._ignore(self.page.click_stop(10.0))
            # The confirmation is best effort: the cancel is already being
            # handled here, and a cancelled read is only a read that did not
            # confirm anything.
            turn = await self._server_final(10.0, propagate_cancel=False)
            if turn is not None:
                if turn.finish == "interrupted":
                    raise AppError(
                        ErrorKind.cancelled,
                        "cancelled: the conversation record confirms the reply stopped "
                        f"({len(turn.text)} characters were generated)",
                        submitted=Submitted.yes,
                    )
                text = judge_record(turn)
                if text is not None:
                    self.progress("the reply finished before the stop took effect")
                    return await self._finish(text, deadline)
            if time.monotonic() >= give_up:
                raise AppError(
                    ErrorKind.cancel_requested,
                    "pressed stop, but the conversation record has not confirmed it; "
                    "the reply may still be generating",
                    submitted=Submitted.yes,
                )
            await asyncio.sleep(2.0)

    async def _finish(self, reply_text: str, deadline: Deadline) -> str:
        """Everything a completed turn owes, whichever way it completed."""
        if not reply_text.strip():
            raise AppError(ErrorKind.error, "scraped an empty reply from ChatGPT")
        if self.conversation.convo_id is None:
            found = await self.conversation.current_id(deadline.remaining("reading the tab"))
            if found is not None:
                self.progress(f"pinned to conversation {found}")
                self.conversation.latch(found)
                await self._fire_latch(found, deadline)
        return reply_text

    async def await_record(self, budget: float) -> str:
        """Wait for the pinned conversation's reply, in the server record alone.

        Nothing is typed and no page is driven, so a resumed request cannot
        disturb the conversation it reads. The cancel flag stops the WAIT, not
        the generation: the reply is not this process's to stop.
        """
        conversation_id = self.conversation.convo_id
        if conversation_id is None:
            raise AppError(
                ErrorKind.no_conversation,
                "there is no conversation to wait on",
                submitted=Submitted.unknown,
            )
        deadline = Deadline.in_seconds(budget)
        while True:
            turn = await self._server_final(min(30.0, deadline.left()))
            if turn is not None:
                text = judge_record(turn)
                if text is not None:
                    return text
            if deadline.expired():
                raise AppError(
                    ErrorKind.incomplete,
                    "the reply has not finished, or the record could not be read, after "
                    f"{budget:.0f}s (conversation {conversation_id})",
                    submitted=Submitted.yes,
                )
            if self._cancel_requested():
                raise AppError(
                    ErrorKind.incomplete,
                    f"stopped waiting for conversation {conversation_id}; the reply may still "
                    "be generating",
                    submitted=Submitted.yes,
                )
            await self._nap(min(_AWAIT_POLL, deadline.left()))

    async def cancel_pinned(self, budget: float) -> str:
        """Stop the pinned conversation's reply, and report how that ended.

        The record is asked first: a turn that is already done has nothing to
        stop, and pressing stop on a finished page is a click nobody asked for.
        """
        deadline = Deadline.in_seconds(budget)
        turn = await self._server_final(min(20.0, deadline.left()))
        if turn is not None and (turn.done or turn.finish is not None):
            text = judge_record(turn)
            if text is not None:
                return text
        await self.conversation.reopen_pinned(deadline)
        return await self._stop_generation(deadline)

    async def _upload_images(self, images: Sequence[str], deadline: Deadline) -> None:
        """Put `images` into the (empty) composer and wait for the uploads.

        Runs before any text is typed and before the submit, so a failure here
        never sends anything.

        What is guaranteed is a COUNT and a STATE, not file identity: the
        composer held nothing, exactly `len(images)` tiles exist afterwards,
        nothing is uploading, and two reads in a row agree. The DOM does not
        say which file a tile is, so two files with the same basename are
        indistinguishable here — and no fingerprint is invented out of DOM
        attributes to pretend otherwise (PR #48 review, round eight).

        Fails closed: anything else, including a state that cannot be read, is
        not sent.
        """
        if not images:
            return
        names = [path.replace("\\", "/").rsplit("/", 1)[-1] for path in images]
        # A composer that already holds attachments is somebody's state, and
        # this tool does not get to guess which of them are its own: clearing
        # the composer is how a user's hand-attached files silently vanish.
        # So the check comes FIRST, before anything on the page is touched
        # (PR #48 review, round six).
        before = await self.page.upload_state(names, deadline.remaining("reading the composer"))
        if before.get("tiles") != 0:
            raise AppError(
                ErrorKind.error,
                "cannot attach images: the ChatGPT composer already holds attachments, and "
                "they are not this run's to remove. Send that message, or remove them in the "
                f"composer, then run the command again ({before})",
                submitted=Submitted.no,
            )
        if not await self.page.tag_upload(deadline.remaining("finding the composer's file input")):
            raise AppError(
                ErrorKind.error,
                "cannot attach images: the composer's file input was not found",
                submitted=Submitted.no,
            )
        await self.page.upload(images, deadline.bounded(120.0, "uploading the images"))
        want = len(images)
        settled = 0
        last: Mapping[str, Any] = {}
        while not deadline.expired():
            if self._cancel_requested():
                raise AppError(
                    ErrorKind.cancelled,
                    "cancelled while the images were uploading; the prompt was not sent",
                    submitted=Submitted.no,
                )
            last = await self.page.upload_state(names, deadline.remaining("reading the upload"))
            step, why = upload_step(last, want)
            if step == "failed":
                raise AppError(ErrorKind.error, f"{why} ({last})", submitted=Submitted.no)
            if step == "settled":
                # A tile can show up a moment before its progressbar does.
                settled += 1
                if settled >= 2:
                    self.progress(f"attached {want} image(s)")
                    return
            else:
                settled = 0
            await asyncio.sleep(0.4)
        raise AppError(
            ErrorKind.error,
            f"images did not finish uploading in time ({last})",
            submitted=Submitted.no,
        )

    # -- the record ---------------------------------------------------------

    async def _server_final(
        self, timeout: float, *, propagate_cancel: bool = True
    ) -> ServerTurn | None:
        """What the conversation record holds about the last turn.

        A read that fails is best effort: there is simply no record to report,
        and the turn goes on without it. A CANCELLATION is not that — the user
        asked to stop, and a recovery that carries on as if the record were
        merely unreadable reports the wrong outcome. So the cancel is raised,
        and only the caller that is already handling a cancel (the stop
        confirmation) asks for it to be swallowed.
        """
        if self.conversation.convo_id is None:
            return None
        try:
            turn = await self.page.server_final(self.conversation.convo_id, timeout)
        except AppError as exc:
            if propagate_cancel and exc.kind is ErrorKind.cancelled:
                raise
            return None
        return None if turn is None else _scrubbed(turn)

    async def _server_verdict(self, timeout: float) -> str | None:
        """The reply the conversation record holds, if the turn has finished."""
        turn = await self._server_final(timeout)
        if turn is None:
            return None
        return judge_record(turn)

    async def _blocking_dialog(self) -> str:
        """The text of a visible dialog, if there is one.

        A read that fails means "no dialog to report" — except when the run was
        cancelled: then the grace must stop, and the turn must say it was
        cancelled rather than that the reply did not complete.
        """
        try:
            return await self.page.blocking_dialog(self.expired_dialog_window)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise
            return ""

    async def _rejection(self, deadline: Deadline) -> PromptRejectedTooLong | None:
        """The too-long refusal this attempt's page is showing, if any.

        Only a phrase that was not there before this message was typed counts:
        a rejection left over from a previous turn would make the reducer cut
        a prompt ChatGPT never refused (corpus case 8.2). A read that fails is
        not evidence of a rejection, so nothing is retried on it.
        """
        rejection = classify_rejection(
            await self._rejection_reading(deadline), baseline=self._rejection_before
        )
        if rejection is None:
            return None
        self.progress(f"ChatGPT refused the message as too long: {rejection.evidence!r}")
        return rejection.error()

    async def _rejection_reading(self, deadline: Deadline) -> RejectionReading:
        """What the page says back about a message, best effort.

        A read that fails is "the page said nothing": a timeout here is not a
        refusal, and treating it as one would make the turn retry a prompt
        nobody rejected.

        A cancellation is the exception, and it must not be swallowed here.
        This is read before Enter is pressed: a run the user asked to stop must
        not go on to send the prompt, and one cancelled during the submit
        ladder must not keep pressing send. `_server_final` and
        `_blocking_dialog` already have exactly this policy.
        """
        try:
            # The read is bounded by the turn's deadline: a window of its
            # own would let the page be asked for more time than the turn
            # has left, and the answer would arrive after the deadline of
            # the turn it belongs to (review, round eleven).
            return await self.page.rejection(
                deadline.bounded(_REJECTION_READ, "reading the refusal")
            )
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise
            return RejectionReading()

    # -- helpers ------------------------------------------------------------

    async def _user_turns(self, deadline: Deadline) -> UserTurns:
        """The user turns the page is showing.

        A page that cannot be read raises. An unreadable page is not a page
        with no user turns, and the difference is the whole submit evidence:
        the Rust reference swallows the error and reads an empty snapshot
        (`unwrap_or_default`), which is what let a failed probe look like a
        prompt that never landed — and the fallback ladder then sent it a
        second time.
        """
        budget = deadline.remaining("reading the user turns")
        return await self.page.user_turns(budget)

    async def _read_baseline(self, deadline: Deadline) -> UserTurns:
        """The user turns the page showed before the prompt.

        A tab that chrome-use has lost is recoverable before anything was
        said: there is nothing to reattach to, and nothing was sent, so a
        fresh chat is safe (corpus case 5.2). The Rust reference reaches the
        same place through its submit-failure retry.
        """
        try:
            return await self._user_turns(deadline)
        except AppError as exc:
            if not _is_detached(exc.message):
                raise
            if self.conversation.convo_id is not None:
                self.progress("the ChatGPT tab went away; reopening the conversation")
                await self.conversation.reopen_pinned(deadline)
            else:
                self.progress(
                    "the ChatGPT tab went away before the first turn; opening a fresh chat"
                )
                await self.conversation.reopen_fresh(deadline)
            return await self._user_turns(deadline)

    async def _server_says_the_turn_is_over(self, deadline: Deadline) -> bool:
        """Does the conversation record show the last turn as finished?

        The record is authoritative; the page is just a keyboard. A keyboard
        that has locked up may be reset — but only once the record says the
        turn closed, so that a reload cannot interrupt a reply that is still
        running.
        """
        turn = await self._server_final(min(self.expired_verdict_window, deadline.left()))
        return turn is not None and turn.done

    async def _assistant_count(
        self, deadline: Deadline, *, allow_detached: bool = False
    ) -> int | None:
        """The number of assistant turns on the page — `None` when the page
        could not be read.

        `None` means *unknown*, not *none*: the Rust reference reads an
        unreadable page as zero (`unwrap_or(0)`), and a zero baseline lets
        the previous turn's assistant message pass for this turn's answer
        (corpus case 4.1). A timeout or a cancellation is raised: the browser
        did not answer, and that is not evidence about the page.

        A LOST TAB is unknown too, when the caller can live with it: the
        observation phase reattaches to the conversation and reads the count
        again. Before the prompt is sent, a lost tab is fatal — there is
        nothing to send it to.
        """
        budget = deadline.remaining("reading the assistant turns")
        reading = await self.page.state(budget)
        if reading.kind is ReadingKind.detached:
            if allow_detached:
                return None
            raise AppError(
                ErrorKind.error,
                f"the ChatGPT tab this run was driving is gone: {reading.detail}",
            )
        state = _state_of(reading)
        return None if state is None else state.assistant_count

    def _cancel_requested(self) -> bool:
        return self.cancelled is not None and self.cancelled()

    async def _nap(self, seconds: float) -> None:
        """Sleep, in slices, so a cancellation is noticed quickly."""
        until = time.monotonic() + seconds
        while not self._cancel_requested():
            remaining = until - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.2, remaining))


def _is_detached(message: str) -> bool:
    """Did chrome-use lose the tab this run was driving?

    chrome-use says so in its own words ("the tab this command was driving is
    gone"), and the port answers that one the way the reference does: the
    conversation is on the server, so the tab can be reopened.
    """
    return "driving is gone" in message


def _state_of(reading: PageReading) -> PageState | None:
    """The state of a reading — or an error, when the tab is gone.

    A detached tab is not a quiet page: the channel lost the browser tab it
    was driving, and the turn cannot go on there.
    """
    if reading.kind is ReadingKind.detached:
        raise AppError(
            ErrorKind.error,
            f"the ChatGPT tab this run was driving is gone: {reading.detail}",
        )
    return reading.state


def _scrubbed(turn: ServerTurn) -> ServerTurn:
    """The record's turn, without the markers the page shows and a reader does not."""
    return ServerTurn(
        done=turn.done,
        text=strip_private_markers(turn.text),
        finish=turn.finish,
        reason=turn.reason,
    )
