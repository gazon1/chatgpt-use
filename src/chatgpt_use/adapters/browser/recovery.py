"""The page recovery policy: get back to the pinned chat, and never resend.

The turn did not fail — the *page* did (corpus section 7). A chat that refuses
to load, a tab that went away, a page stuck showing a turn the server has
already finished: in every one of those the conversation is still on the
server, so the answer is to go back to it — never to start another chat, and
never to type the prompt again.

This module decides the policy; the page adapter only observes and acts. The
ladder is the issue's, and every rung is bounded:

1. the temporary chat-loading limit's own **Retry**, pressed at most once per
   turn — and only when the panel that shows the limit holds a visible,
   enabled button (corpus 7.1);
2. otherwise a **bounded in-place reattach** to the pinned conversation, with
   a finite backoff (corpus 7.2);
3. and at most one full navigation to `/c/<id>`, which `reopen_pinned`
   already does as its own fallback (corpus 7.3).

There is no fresh chat anywhere in here. A pinned request that cannot be
recovered fails and names the conversation, which is the honest answer: the
context lives in that chat, and answering from another one is worse than an
error (corpus 1.3).

The account-wide throttle is deliberately not in this ladder (corpus 7.4): it
is the account cooling down, not one page misbehaving, and retrying it only
digs deeper. It is handed back to the caller, which keeps the existing cooldown
path — the mode decides what to do about a throttle, and it does not do it
here.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from ...domain.errors import AppError, ErrorKind
from ...domain.turn import (
    Deadline,
    Observation,
    PageReading,
    PageView,
    ReadingKind,
    is_transient,
    observe,
)
from .conversation import Conversation
from .page import Page

__all__ = [
    "PROBE_WINDOW",
    "RECOVERY_WINDOW",
    "RETRY_BACKOFF",
    "RETRY_SETTLE",
    "SETTLE_POLL",
    "ChatLoadRecovery",
]

#: The pause before the single reattach, in seconds. ONE reattach per turn is
#: what makes "at most one full navigation" true, so this is a pause, not a
#: ladder: there is no second step to wait for.
RETRY_BACKOFF = 2.0

#: How long the page is given to settle after the limit's own Retry was
#: pressed. A press whose outcome cannot be read is not evidence the recovery
#: worked (corpus 7.3 wants the navigation as the fallback for exactly this).
RETRY_SETTLE = 15.0

#: How often the page is re-read while waiting for the limit to clear.
SETTLE_POLL = 1.0

#: The window every probe of this module may take. A recovery is a small
#: side step of a turn, not a turn of its own, so it never asks the browser
#: for more than this.
PROBE_WINDOW = 20.0

#: The whole window a recovery may spend, however much of the turn is left. A
#: recovery that ate the turn's budget would leave nothing to report the
#: failure with, and the caller would hear a bare timeout instead of "the page
#: would not load" — which is the one thing it needs to know (corpus 7.3).
RECOVERY_WINDOW = 45.0


class ChatLoadRecovery:
    """Recover a page that is refusing to load, or say that it could not."""

    def __init__(
        self,
        page: Page,
        conversation: Conversation,
        *,
        progress: Callable[[str], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        backoff: float = RETRY_BACKOFF,
        retry_settle: float = RETRY_SETTLE,
        settle_poll: float = SETTLE_POLL,
        window: float = RECOVERY_WINDOW,
    ) -> None:
        self.page = page
        self.conversation = conversation
        self.progress = progress or (lambda _message: None)
        #: The turn's cancel flag. A recovery is a wait, and a wait the user
        #: cannot interrupt is a wait that holds the surface lock for nothing.
        self.cancelled = cancelled
        self.backoff = backoff
        self.retry_settle = retry_settle
        self.settle_poll = settle_poll
        self.window = window
        #: Set once this turn has pressed a Retry. The issue allows one per
        #: recovery episode; one per turn is the stricter reading, and it is
        #: the safe one — a page that ignored the first press will ignore the
        #: second, and every press is a click in the user's browser.
        self.retried = False
        #: How many times this turn has reattached. ONE owner of that budget:
        #: `reopen_pinned()` may itself fall back to a full navigation, so a
        #: second reattach would be a second navigation to the same chat — more
        #: requests against a surface that throttles on them, for a page that
        #: had just proved it would not load.
        self.navigated = False

    def cancelled_error(self) -> AppError:
        """The error a cancel is reported as.

        A cancel is not a failed recovery. Reporting it as "the page would not
        load" tells the user something false about their own browser, and hides
        the fact that they asked to stop.

        It says NOTHING about the submission: a recovery may run before the
        prompt was typed and after it was sent, and this module cannot tell
        which. The turn owns that flag — it is the only thing that knows when
        the submit happened — so the error claims nothing here, and the caller
        fills it in (the channel's classification has the last word).
        """
        return AppError(
            ErrorKind.cancelled,
            "cancelled while the ChatGPT page was being recovered",
        )

    async def ensure_ready(
        self, deadline: Deadline, *, first: PageView | None = None
    ) -> Observation:
        """What the page is showing, recovering it while the state is transient.

        The single entry point the turn needs. A `rate_limited` observation is
        returned as it is: the cooldown belongs to the caller (corpus 7.4).

        `first` is a reading the caller already took: every probe is a
        `chrome-use` process, and the page surface is throttled on requests, so
        a caller that just observed the page does not make it observe again.
        The same goes for the end of the recovery: a ladder that worked hands
        back the observation it ended on, and the page is not read again.
        """
        # One read always happens, on the caller's budget: it is the answer the
        # caller needs whatever happens next, and it costs one probe.
        view = first if first is not None else await self.observe(deadline)
        observation = view.observation
        # The ladder below spends the recovery's OWN budget — never more than
        # `window`, and never more than the turn has left — so an unrecoverable
        # page fails here instead of draining the turn (corpus 7.3).
        capped = Deadline(
            at=min(deadline.at, time.monotonic() + self.window),
            budget=min(self.window, deadline.left()),
        )
        # ONE episode per call. Every rung of the ladder is once-per-turn
        # anyway — one Retry press, one reattach, one navigation — so a second
        # episode could only repeat what the first just proved would not work.
        # The budgets that matter live on this object (`retried`, `navigated`),
        # not on a count of episodes.
        if is_transient(observation):
            if self._cancel_requested():
                raise self.cancelled_error()
            if not capped.expired():
                # The episode hands back the observation it ended on: the
                # recovery already READ the page to know it worked, so reading
                # it again would be another `chrome-use` process against a
                # surface that throttles on requests.
                recovered = await self._episode(capped, view)
                if recovered is not None:
                    observation = recovered
        return observation

    async def observe(self, deadline: Deadline) -> PageView:
        """What the page is showing, in the vocabulary the policy is written in.

        The limit panel's own answer (the message, and whether it offers a
        usable Retry) comes back with the observation: it was read by the same
        probe, and asking again would cost another request against a surface
        that throttles on them.
        """
        reading = await self.page.state(deadline.bounded(PROBE_WINDOW, "reading the page"))
        loading = None
        if _worth_limit_probe(reading):
            # Only asked when the state does not already explain the page:
            # every probe is a `chrome-use` process, and the throttle is
            # decided from the cheaper read.
            loading = await self.page.chat_loading(
                deadline.bounded(PROBE_WINDOW, "probing the load limit")
            )
        observation, _detail = observe(reading, loading=loading)
        return PageView(observation=observation, loading=loading)

    # -- the ladder ---------------------------------------------------------

    async def _episode(self, deadline: Deadline, view: PageView) -> Observation | None:
        """One pass down the ladder.

        The observation the page ended on when it became usable, `None` when
        the ladder did not save it. The observation is the one the recovery
        already read — it is not read again afterwards.
        """
        if view.observation is Observation.chat_loading:
            settled = await self._retry_once(deadline, view)
            if settled is not None:
                return settled
        return await self._reattach(deadline)

    async def _retry_once(self, deadline: Deadline, view: PageView) -> Observation | None:
        """Press the limit panel's own Retry, at most once, and verify it worked.

        The press happens only when the panel that shows the limit holds a
        visible, enabled Retry: the probe reports the message and the control
        together, so the decision cannot be made on a stale read of either.
        That probe is the one the caller already paid for — it is carried in
        the view, and it is not repeated here.

        The CHECK right before the press is the click probe itself: it looks
        for the panel again and clicks only a visible, enabled, reachable
        Retry, so a panel that changed since the reading above is not
        pressed. The reading decides whether a press is worth attempting; the
        click probe decides whether it happened.
        """
        if self.retried:
            self.progress("the load limit's Retry was already pressed once; not pressing it again")
            return None
        probe = view.loading
        if probe is None or not probe.loading or not probe.retry:
            return None
        # The settle window has to fit in what the turn has left, or the press
        # cannot be judged — and an unjudged press is what corpus 7.3 exists
        # to avoid.
        if deadline.left() <= self.retry_settle + self.settle_poll:
            return None
        self.retried = True
        pressed = await self.page.click_retry(deadline.bounded(PROBE_WINDOW, "pressing Retry"))
        if not pressed.retry:
            self.progress(
                "the load limit panel offered no usable Retry control; reattaching instead"
            )
            return None
        self.progress(
            "the chat hit its own temporary load limit; pressed its Retry, and am "
            f"waiting up to {self.retry_settle:.0f}s for the chat to load"
        )
        return await self._settled(deadline, self.retry_settle)

    async def _reattach(self, deadline: Deadline) -> Observation | None:
        """Go back to the pinned conversation once, and check it came back.

        `reopen_pinned()` is already self-sufficient: it tries the app's own
        sidebar link and falls back to ONE full navigation. Wrapping it in a
        loop meant a second full navigation to the same URL when the first did
        not restore the composer — more requests against a surface that
        rate-limits on them, for a page that had just proved it would not load.

        So: one pause, one reattach, then the truth about what happened.

        The observation of the reattached page is returned when it came back,
        so the caller does not have to read the page a second time to learn
        what the recovery already read.
        """
        if self.conversation.convo_id is None:
            # Nothing to go back to — the id only exists once a turn has been
            # persisted — and a pinned request is never recovered into another
            # chat. The caller reports what it saw.
            return None
        if self.navigated:
            # The budget is spent. This is checked HERE and not only by the
            # episode count, so no future change to the ladder can quietly buy
            # a second navigation.
            self.progress("the pinned conversation was already reopened once; not navigating again")
            return None
        self.navigated = True
        pause = self.backoff
        if deadline.left() <= pause:
            return None
        self.progress("recovering the page: reattaching to the pinned conversation")
        await self._nap(pause)
        if self._cancel_requested():
            raise self.cancelled_error()
        try:
            await self.conversation.reopen_pinned(deadline)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise self.cancelled_error() from None
            if exc.kind is ErrorKind.timeout:
                # The recovery's own window closed while the navigation ran:
                # the ladder is over, and the caller reports the outcome.
                return None
            self.progress(f"reattaching did not work: {exc.message}")
            return None
        try:
            observation = (await self.observe(deadline)).observation
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                raise self.cancelled_error() from None
            if exc.kind is ErrorKind.timeout:
                return None
            raise
        return observation if observation is Observation.ready else None

    async def _settled(self, deadline: Deadline, seconds: float) -> Observation | None:
        """Wait up to `seconds` for the page to stop showing the limit.

        The wait gets its own deadline, bounded by the caller's: a probe handed
        the turn's whole remaining budget can outlive the window it was meant to
        spend on settling, and the turn is left with less than it agreed to.
        Every probe and every nap below spends this one.

        The observation that ended the wait is returned, so the caller learns
        what the page showed without reading it again.
        """
        settle = Deadline(
            at=min(deadline.at, time.monotonic() + seconds),
            budget=min(seconds, deadline.left()),
        )
        while not settle.expired():
            if self._cancel_requested():
                raise self.cancelled_error()
            try:
                observation = (await self.observe(settle)).observation
            except AppError as exc:
                if exc.kind is ErrorKind.cancelled:
                    raise self.cancelled_error() from None
                if exc.kind is ErrorKind.timeout:
                    # The window closed while the probe ran: the wait is over.
                    return None
                raise
            if observation is Observation.ready:
                return observation
            await self._nap(min(self.settle_poll, settle.left()))
        return None

    async def _nap(self, seconds: float) -> None:
        """Sleep, in slices, so a cancel during a recovery is noticed."""
        until = time.monotonic() + seconds
        while not self._cancel_requested():
            left = until - time.monotonic()
            if left <= 0:
                return
            await asyncio.sleep(min(0.2, left))

    def _cancel_requested(self) -> bool:
        return self.cancelled is not None and self.cancelled()


def _worth_limit_probe(reading: PageReading) -> bool:
    """Is the chat-loading probe worth a `chrome-use` process?

    A lost tab has no page to ask, and a rate-limited page has already said so;
    neither can be showing the limit. Everything else might be — and the limit
    is precisely the case where the state looks like "no composer yet".
    """
    if reading.kind is ReadingKind.detached:
        return False
    return not (reading.state is not None and reading.state.limited)
