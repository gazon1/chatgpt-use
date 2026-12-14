"""The page recovery policy, decided offline (issue #32, corpus section 7).

Two things are guarded here, and they are the two that a live page would
decide instead:

- **The classification.** `observe` maps what the adapter read to the one
  vocabulary the policy is written in, and the precedence between the two
  limits is the whole point: the chat-specific limit recovers, the
  account-wide throttle cools down, and confusing them recovers a page that
  must be left alone.
- **The ladder.** Retry once, then a bounded reattach, then stop. Every bound
  is asserted, because an unbounded one is exactly what corpus 7.2 and 7.3
  forbid.

No test here opens a browser: the page is a small fake, and `chrome-use` is
never started.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import pytest

from chatgpt_use.adapters.browser.conversation import Conversation
from chatgpt_use.adapters.browser.recovery import ChatLoadRecovery
from chatgpt_use.domain.errors import AppError, ErrorKind
from chatgpt_use.domain.turn import (
    ChatLoading,
    CloseOutcome,
    ComposerState,
    Deadline,
    LoginProbe,
    Observation,
    PageReading,
    PageState,
    ReadingKind,
    is_transient,
    observe,
)

LIMIT = "A temporary limit is preventing this chat from loading. Try again later."


# ---------------------------------------------------------------------------
# The classification
# ---------------------------------------------------------------------------


def _ok(**state: object) -> PageReading:
    return PageReading(kind=ReadingKind.ok, state=PageState(**state))  # ty: ignore[invalid-argument-type]


def test_the_chat_limit_is_recovered_and_the_throttle_is_not() -> None:
    """7.1 vs 7.4 — the two limits are different pages and different answers."""
    chat, _ = observe(_ok(convo="c"), loading=ChatLoading(loading=True, message=LIMIT))
    throttle, _ = observe(_ok(convo="c", limited=True))
    assert chat is Observation.chat_loading
    assert throttle is Observation.rate_limited
    assert is_transient(chat)
    assert not is_transient(throttle), "a throttle is a cooldown, not a page to retry"


def test_the_chat_limit_outranks_the_throttle_when_both_are_read() -> None:
    """The chat-specific claim wins: the account may be fine, and only this
    chat is refused."""
    observation, detail = observe(
        _ok(convo="c", limited=True),
        loading=ChatLoading(loading=True, message=LIMIT, retry=True),
    )
    assert observation is Observation.chat_loading
    assert detail == LIMIT


def test_a_lost_tab_outranks_every_other_read() -> None:
    """A detached reading is not a page state at all: nothing else applies."""
    observation, detail = observe(
        PageReading(kind=ReadingKind.detached, detail="driving is gone"),
        loading=ChatLoading(loading=True, message=LIMIT),
    )
    assert observation is Observation.detached
    assert detail == "driving is gone"


def test_a_login_page_and_an_unknown_dialog_are_their_own_observations() -> None:
    login, _ = observe(
        _ok(convo=""), login=LoginProbe(login=True, path="/auth/login", title="Log in")
    )
    assert login is Observation.login_required
    blocked, detail = observe(_ok(convo="c"), dialog="Your plan does not include this")
    assert blocked is Observation.blocked
    assert detail == "Your plan does not include this"


def test_an_unreadable_page_is_not_a_ready_one() -> None:
    """An unreadable page is no evidence, and it is never called ready."""
    observation, _ = observe(PageReading(kind=ReadingKind.unreadable))
    assert observation is Observation.unreadable
    assert not is_transient(observation), "an unreadable page is re-read, not reloaded"


def test_a_ready_composer_and_a_generating_one_are_told_apart() -> None:
    ready, _ = observe(_ok(convo="c"), composer=ComposerState(composer=True))
    generating, _ = observe(_ok(convo="c", stop=True))
    assert ready is Observation.ready
    assert generating is Observation.generating
    assert not is_transient(generating)


def test_a_page_with_no_composer_and_no_explanation_is_a_page_that_did_not_render() -> None:
    """The composer probe looked and found none: that is a page to reattach,
    not a quiet, finished one."""
    observation, _ = observe(_ok(convo="c"), composer=ComposerState(composer=False))
    assert observation is Observation.detached


# ---------------------------------------------------------------------------
# The ladder, over a fake page
# ---------------------------------------------------------------------------


class FakePage:
    """A page that answers from a script, with no browser behind it."""

    def __init__(self, *, convo: str = "chat-1") -> None:
        self.convo = convo
        self.limit = ChatLoading()
        self.reading = PageReading(kind=ReadingKind.ok, state=PageState(convo=convo))
        #: How many times the limit's Retry was pressed, and how often probed.
        self.retries = 0
        self.limit_probes = 0
        #: How many times the page was read at all.
        self.states = 0
        #: What pressing Retry does: by default it clears the limit.
        self.on_retry: Callable[[], None] = self._clear
        #: Whether the sidebar's in-place switch works, and what it does.
        self.in_place = True
        self.on_in_place = self._clear
        self.opened: list[str] = []
        self.closed = 0
        self.closed_owned = 0

    def _clear(self) -> None:
        self.limit = ChatLoading()

    async def state(self, timeout: float) -> PageReading:
        self.states += 1
        return self.reading

    async def chat_loading(self, timeout: float) -> ChatLoading:
        self.limit_probes += 1
        return self.limit

    async def click_retry(self, timeout: float) -> ChatLoading:
        probe = self.limit
        if not probe.loading or not probe.retry:
            return ChatLoading(message=probe.message, retry=False)
        self.retries += 1
        self.on_retry()
        return ChatLoading(message=probe.message, retry=True)

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        if self.in_place:
            self.on_in_place()
        return self.in_place

    async def composer(self, timeout: float) -> ComposerState:
        """The composer is there once the chat is not refusing to load."""
        return ComposerState(composer=not self.limit.loading)

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        self.opened.append(url)

    async def close(self, timeout: float) -> CloseOutcome:
        self.closed += 1
        return CloseOutcome.closed

    async def close_owned(self, timeout: float) -> CloseOutcome:
        self.closed_owned += 1
        return CloseOutcome.closed


def _recovery(page: FakePage, conversation: Conversation | None = None, **kwargs: object):
    convo = conversation or Conversation(page)  # ty: ignore[invalid-argument-type]
    defaults: dict[str, object] = {
        "backoff": 0.01,
        "retry_settle": 0.02,
        "settle_poll": 0.01,
        "window": 2.0,
    }
    defaults.update(kwargs)
    return ChatLoadRecovery(page, convo, **defaults), convo  # ty: ignore[invalid-argument-type]


def test_the_retry_is_pressed_once_even_when_the_page_keeps_showing_the_limit() -> None:
    """7.1 — the panel's Retry is pressed, and never a second time."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=True)
    page.on_retry = lambda: None  # the panel stays, forever
    recovery, _ = _recovery(page)

    asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert page.retries == 1
    # A second episode is refused for the same turn.
    asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))
    assert page.retries == 1, "one Retry per turn, however many episodes run"


def test_nothing_is_pressed_when_the_panel_has_no_usable_retry() -> None:
    """7.2 — no Retry control means no click, and the reattach takes over."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    page.in_place = True
    recovery, conversation = _recovery(page)
    conversation.latch("chat-1")

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert page.retries == 0
    assert observation is Observation.ready


def test_the_reattach_is_the_pinned_conversation_and_never_a_fresh_chat() -> None:
    """7.2 — the recovery goes back to the chat it was pinned to."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    recovery, conversation = _recovery(page)
    conversation.latch("chat-1")

    asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert conversation.convo_id == "chat-1"
    assert page.opened == [], "the in-place switch worked, so nothing navigated"


def test_an_unpinned_page_is_not_recovered_into_a_chat_it_was_never_in() -> None:
    """A page with no id has nothing to go back to, and no fresh chat is opened
    in its place."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    recovery, conversation = _recovery(page)

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert observation is Observation.chat_loading
    assert conversation.convo_id is None
    assert page.opened == []


def test_the_throttle_is_never_worked_on_by_the_recovery() -> None:
    """7.4 — the cooldown belongs to the caller, and this policy leaves it be."""
    page = FakePage()
    page.reading = PageReading(kind=ReadingKind.ok, state=PageState(convo="chat-1", limited=True))
    recovery, conversation = _recovery(page)
    conversation.latch("chat-1")

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert observation is Observation.rate_limited
    assert page.retries == 0
    assert page.limit_probes == 0, "a throttled page already said what it is"


def test_a_page_that_never_recovers_is_abandoned_after_one_episode() -> None:
    """A page that never recovers is abandoned, not looped over (corpus 7.2)."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    page.in_place = False
    recovery, conversation = _recovery(page)
    conversation.latch("chat-1")

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert observation is Observation.chat_loading
    assert page.retries == 0
    assert page.closed == 0


def test_the_recovery_never_outlives_its_own_window() -> None:
    """The window is the policy's, not the turn's: an unrecoverable page fails
    here instead of draining the budget (corpus 7.3)."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=True)
    page.on_retry = lambda: None
    recovery, conversation = _recovery(page, window=0.0)
    conversation.latch("chat-1")

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(600.0)))

    assert observation is Observation.chat_loading
    # A zero window has no room for any probe at all, so nothing was pressed.
    assert page.retries == 0


def test_a_cancelled_reattach_is_raised_and_not_read_as_a_failed_recovery() -> None:
    """A cancel is the user's, and it is never swallowed into "did not work"."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)

    async def cancelled(convo_id: str, timeout: float) -> bool:
        raise AppError(ErrorKind.cancelled, "the run was cancelled")

    page.open_convo_in_place = cancelled
    recovery, conversation = _recovery(page)
    conversation.latch("chat-1")

    with pytest.raises(AppError) as caught:
        asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert caught.value.kind is ErrorKind.cancelled


def test_the_recovery_does_not_claim_whether_the_prompt_was_sent() -> None:
    """The recovery cannot know: it runs both before a prompt is typed and after
    one was sent. It says so by claiming nothing — the turn owns that flag, and
    a recovery that guessed "not sent" could talk a caller into sending the
    same prompt twice."""
    page = FakePage()
    recovery, _ = _recovery(page)

    error = recovery.cancelled_error()

    assert error.kind is ErrorKind.cancelled
    assert error.submitted is None, "the recovery has no evidence about the submission"


def test_a_cancel_interrupts_the_recovery_wait() -> None:
    """A recovery is a wait, and a wait the user cannot interrupt would hold the
    shared surface for it. The nap is sliced, so a cancel is noticed promptly —
    and it is RAISED, because a cancel is not a failed recovery."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    page.in_place = False
    cancelled = [False]
    recovery, conversation = _recovery(
        page,
        backoff=30.0,  # a long pause the test must not actually wait out
        window=60.0,
        cancelled=lambda: cancelled[0],
    )
    conversation.latch("chat-1")

    async def body() -> None:
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, cancelled.__setitem__, 0, True)
        started = loop.time()
        with pytest.raises(AppError) as caught:
            await recovery.ensure_ready(Deadline.in_seconds(60.0))
        # The pause was abandoned, not slept through.
        assert loop.time() - started < 2.0
        assert caught.value.kind is ErrorKind.cancelled

    asyncio.run(body())

    assert page.retries == 0


def test_the_settle_wait_spends_only_its_own_window() -> None:
    """A probe handed the turn's whole remaining budget can spend far more than
    the settle window, leaving the turn short of what it agreed to. The wait
    gives every probe a deadline bounded by the settle window instead."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=True)
    page.on_retry = lambda: None  # the panel never clears
    seen: list[float] = []

    async def recording_state(timeout: float):
        seen.append(timeout)
        return page.reading

    page.state = recording_state

    recovery, conversation = _recovery(page, retry_settle=0.3, settle_poll=0.05)
    conversation.latch("chat-1")
    settle = Deadline.in_seconds(0.3)

    asyncio.run(recovery._settled(settle, 0.3))

    assert seen, "the wait probed at least once"
    # No probe was given the whole 60s ceiling: each one is bounded by the
    # 0.3s settle window, and the last may be bounded by what is left of it.
    assert max(seen) <= 0.3 + 0.01, f"a probe asked for {max(seen):.2f}s"


def test_one_read_decides_the_whole_episode() -> None:
    """The page is read once for one decision.

    Every probe is a `chrome-use` process against a surface that throttles on
    requests, so the panel's own answer — does it offer a usable Retry? —
    comes from the reading the caller already paid for, and the ladder does
    not ask the same question again.
    """
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    recovery, _ = _recovery(page)  # nothing to go back to, so no second read

    view = asyncio.run(recovery.observe(Deadline.in_seconds(10.0)))
    assert page.states == 1 and page.limit_probes == 1

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0), first=view))

    assert page.states == 1, "the page was read again for the same decision"
    assert page.limit_probes == 1, "the panel was asked again for the same decision"
    assert observation is Observation.chat_loading


def test_the_navigation_budget_is_owned_by_the_recovery_not_the_episodes() -> None:
    """ONE full navigation per turn, whoever asks.

    `reopen_pinned()` may itself fall back to a full navigation, so a second
    reattach would be a second navigation to the same chat. The budget is held
    on the recovery object, so no number of episodes — or any future change to
    the ladder — can buy another one.
    """
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    page.in_place = False  # the sidebar switch fails, so reopen_pinned navigates
    opened: list[str] = []

    async def opener(url: str, timeout: float, *, profile: str | None = None) -> None:
        opened.append(url)

    page.open = opener
    recovery, conversation = _recovery(page)
    conversation.latch("chat-1")

    asyncio.run(recovery.ensure_ready(Deadline.in_seconds(20.0)))

    assert len(opened) == 1, f"navigated {len(opened)} times: {opened}"
    assert recovery.navigated is True

    # And a LATER episode — the shape a future ladder change could reintroduce —
    # still cannot navigate: the budget is on the recovery, not on the count.
    assert asyncio.run(recovery._reattach(Deadline.in_seconds(20.0))) is None
    assert len(opened) == 1, f"a later episode navigated again: {opened}"


def test_a_recovery_that_worked_does_not_read_the_page_again() -> None:
    """The recovery already read the page to know it worked — it must not read
    it a second time to find out.

    Every probe is a `chrome-use` process against a surface that throttles on
    requests, so the extra read at the end of a successful recovery is a
    request for an answer the recovery already holds.
    """
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=True)
    recovery, _ = _recovery(page)

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert observation is Observation.ready
    # One read to decide, one to confirm that the page came back — and no
    # third read to learn what the second one already said.
    assert page.states == 2, f"the page was read {page.states} times"
    assert page.limit_probes == 2, f"the panel was probed {page.limit_probes} times"


def test_a_reattach_that_worked_does_not_read_the_page_again() -> None:
    """The same for the other rung of the ladder: the reattach reads the page
    to see whether it came back, and that reading is the answer."""
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
    recovery, conversation = _recovery(page)
    conversation.latch("chat-1")

    observation = asyncio.run(recovery.ensure_ready(Deadline.in_seconds(10.0)))

    assert observation is Observation.ready
    assert page.states == 2, f"the page was read {page.states} times"
    assert page.limit_probes == 2, f"the panel was probed {page.limit_probes} times"


def test_the_retry_is_checked_again_right_before_it_is_pressed() -> None:
    """The panel may have changed since the reading that offered the Retry.

    The reading decides whether a press is worth attempting; the click probe
    itself looks for the panel again and clicks only a visible, enabled,
    reachable Retry. A panel that is no longer there is not pressed — that is
    what protects the user from a stale DOM.
    """
    page = FakePage()
    page.limit = ChatLoading(loading=True, message=LIMIT, retry=True)
    recovery, _ = _recovery(page)

    async def body() -> Observation:
        view = await recovery.observe(Deadline.in_seconds(10.0))
        # The panel changed between the reading and the press.
        page.limit = ChatLoading(loading=True, message=LIMIT, retry=False)
        return await recovery.ensure_ready(Deadline.in_seconds(10.0), first=view)

    observation = asyncio.run(body())

    assert page.retries == 0, "a Retry that was no longer there was pressed"
    assert observation is Observation.chat_loading
