"""The turn state machine, and the failure corpus it decides (issue #15).

Two kinds of test live here:

- **Corpus parity.** The cases the Rust suite decides offline
  (`src/contract/corpus.rs`) are decided here too, with the same assertions.
  A case that the Python port decides differently is a behaviour change, and
  the corpus is what says a behaviour change is not allowed.
- **The state machine itself.** A fake page answers the probes; no Chrome,
  no chatgpt.com, no `chrome-use` session is ever touched.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

import pytest

from chatgpt_use.adapters.browser.conversation import Conversation
from chatgpt_use.adapters.browser.turn import TurnRunner
from chatgpt_use.domain.errors import AppError, ErrorKind, Submitted
from chatgpt_use.domain.turn import (
    LOST_POLLS_BEFORE_REATTACH,
    ComposerState,
    Deadline,
    Fingerprint,
    LoginProbe,
    PageState,
    SendOptions,
    ServerTurn,
    SubmitFailure,
    SubmitFailureKind,
    UserTurns,
    classify,
    composer_fingerprint,
    convo_drift,
    judge_record,
    reattach_after,
    user_turn_rose,
)

# ---------------------------------------------------------------------------
# The corpus, decided offline
# ---------------------------------------------------------------------------


def test_case_1_1_an_unpinned_turn_is_not_blocked() -> None:
    """1.1 — a fresh chat has no conversation id yet, and that must not stop
    the first turn: ChatGPT only puts `/c/<id>` in the URL once the first
    turn is persisted."""
    assert convo_drift(None, None) is None
    assert convo_drift(None, "some-other-chat") is None


def test_case_1_3_a_drifted_conversation_fails_closed() -> None:
    """1.3 — the tab drifted off the pinned conversation: the turn must fail
    closed, naming both conversations, instead of answering from the wrong
    chat."""
    message = convo_drift("A", "B")
    assert message is not None
    assert "A" in message and "B" in message, message
    # A blank new chat is a drift too, not a place to continue.
    message = convo_drift("A", None)
    assert message is not None
    assert "A" in message, message


def test_case_2_3_one_miss_does_not_reattach() -> None:
    """2.3 — one failed poll is a hiccup; only a run of them means the tab is
    gone."""
    assert LOST_POLLS_BEFORE_REATTACH == 3
    assert not reattach_after(1)
    assert not reattach_after(2)
    assert reattach_after(3)


def test_case_3_1_an_ambiguous_submit_is_typed_and_never_resent() -> None:
    """3.1 — an ambiguous submit is typed as such and is never retried."""
    error = SubmitFailure(SubmitFailureKind.ambiguous, "the page did not answer").into_error()
    assert error.kind is ErrorKind.submit_unknown
    assert error.submitted is Submitted.unknown

    # A failure BEFORE the prompt was sent stays retryable: untyped, and the
    # classification is what says "not sent".
    before = SubmitFailure(SubmitFailureKind.before_submit, "the composer was gone").into_error()
    assert before.kind is ErrorKind.error
    typed = classify(before, False)
    assert typed.kind is ErrorKind.not_submitted
    assert typed.submitted is Submitted.no


def test_case_4_1_an_unfinished_turn_yields_no_reply() -> None:
    """4.1 — an unfinished turn yields no reply, so the previous turn's text is
    never scraped as this turn's answer."""
    previous = ServerTurn(done=False, text="the previous turn's text")
    assert judge_record(previous) is None

    finished = ServerTurn(done=True, text="this turn's text", finish="stop")
    assert judge_record(finished) == "this turn's text"


def test_an_interrupted_reply_is_a_failure_and_not_a_reply() -> None:
    """A turn that was interrupted or cut off is partial text, not a reply."""
    with pytest.raises(AppError) as caught:
        judge_record(ServerTurn(done=True, text="half a reply", finish="interrupted"))
    assert caught.value.kind is ErrorKind.incomplete
    assert caught.value.submitted is Submitted.yes


def test_a_new_user_turn_is_the_evidence_that_a_prompt_was_sent() -> None:
    """The composer being empty is not evidence; a new user turn is."""
    # A fresh chat.
    assert user_turn_rose(UserTurns(count=0), UserTurns(count=1, ids=("u1",), known=("u1",)))
    assert not user_turn_rose(UserTurns(count=0), UserTurns(count=0))
    # An old turn that scrolls back into view keeps its identity, and is not
    # a submit; a new one is, even when the count does not move.
    base = UserTurns(count=1, ids=("u2",), known=("u1", "u2"))
    assert not user_turn_rose(base, UserTurns(count=2, ids=("u1", "u2"), known=("u1", "u2")))
    # Without identities on both sides the count decides.
    assert user_turn_rose(UserTurns(count=2), UserTurns(count=3))
    assert not user_turn_rose(UserTurns(count=2), UserTurns(count=2))
    assert user_turn_rose(UserTurns(count=1, ids=("u1",)), UserTurns(count=2, ids=("u1",)))


# ---------------------------------------------------------------------------
# The state machine, over a fake page
# ---------------------------------------------------------------------------


class FakePage:
    """A page that answers from a script, with no browser behind it."""

    def __init__(
        self,
        *,
        reply: str = "the reply",
        convo: str = "chat-1",
        assistant_count: int = 0,
        atext: str = "",
    ) -> None:
        self.reply = reply
        self.convo = convo
        self.assistant_count = assistant_count
        self.atext = atext
        self.composer_present = True
        self.text = ""
        self.user_count = 0
        self.presses = 0
        self.inserts = 0
        self.stops = 0
        self.opened: list[str] = []
        #: The profiles the navigations asked for.
        self.opened_profiles: list[str | None] = []
        #: The conversations the app's own sidebar was asked to switch to.
        self.in_place_opens: list[str] = []
        #: Whether switching through the sidebar works.
        self.in_place_open = False
        #: Whether a navigation brings the tab back to the conversation.
        self.navigation_switches = True
        #: What the conversation record holds about the last turn.
        self.final_turn: ServerTurn | None = None
        #: Set to make the next insert fail.
        self.insert_error: AppError | None = None
        #: Set to make the next Enter press fail.
        self.press_error: AppError | None = None
        #: Set to make the submit land without a reply coming back.
        self.reply_on_submit = True
        #: Set to make the page answer with something else than an exception.
        self.press_raises: BaseException | None = None
        #: Set to make the page raise something that is not an AppError.
        self.user_turns_raises: BaseException | None = None
        #: The state the page shows from the moment the prompt was sent; the
        #: argument counts the reads since then.
        self.after_submit: Callable[[int], PageState] | None = None
        #: How long the typing of the message takes.
        self.insert_delay = 0.0
        #: How long the Enter press takes before the browser gives up.
        self.press_delay = 0.0
        #: How long the page takes to answer once the prompt was sent.
        self.hang_after_submit = 0.0
        #: Every timeout the page was asked for.
        self.timeouts: list[float] = []
        self._reads = 0
        self._sent = False

    # -- the probes the state machine asks for ------------------------------

    async def composer(self, timeout: float) -> ComposerState:
        self.timeouts.append(timeout)
        return ComposerState(composer=self.composer_present)

    async def state(self, timeout: float) -> PageState:
        self.timeouts.append(timeout)
        if self.hang_after_submit and self._sent:
            # The browser does not answer within the time it was given.
            await asyncio.sleep(min(timeout, self.hang_after_submit))
            raise AppError(ErrorKind.timeout, "chrome-use eval timed out")
        if self.after_submit is not None and self._sent:
            self._reads += 1
            return self.after_submit(self._reads)
        return PageState(
            convo=self.convo,
            user_count=self.user_count,
            assistant_count=self.assistant_count,
            atext=self.atext,
        )

    async def user_turns(self, timeout: float) -> UserTurns:
        self.timeouts.append(timeout)
        if self._sent and self.user_turns_raises is not None:
            raise self.user_turns_raises
        return UserTurns(count=self.user_count)

    async def fingerprint(self, timeout: float) -> Fingerprint:
        self.timeouts.append(timeout)
        count, digest = composer_fingerprint(self.text)
        return Fingerprint(n=count, h=digest)

    async def login(self, timeout: float) -> LoginProbe:
        return LoginProbe()

    async def blocking_dialog(self, timeout: float) -> str:
        return ""

    async def last_assistant(self, timeout: float) -> str:
        return self.reply

    async def convo_id(self, timeout: float) -> str:
        return self.convo

    async def insert_text(self, text: str, timeout: float) -> bool:
        self.inserts += 1
        self.timeouts.append(timeout)
        if self.insert_delay:
            await asyncio.sleep(self.insert_delay)
        if self.insert_error is not None:
            error, self.insert_error = self.insert_error, None
            raise error
        self.text += text
        return True

    async def clear_composer(self, timeout: float) -> bool:
        self.text = ""
        return True

    async def dispatch_enter(self, timeout: float) -> bool:
        self._submit()
        return True

    async def click(self, selector: str, timeout: float) -> None:
        return None

    async def click_stop(self, timeout: float) -> bool:
        self.stops += 1
        return True

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        return True

    async def press(self, key: str, timeout: float) -> None:
        self.presses += 1
        self.timeouts.append(timeout)
        if self.press_delay:
            # The browser takes too long, and the Enter may or may not have
            # reached the page.
            await asyncio.sleep(self.press_delay)
            raise AppError(ErrorKind.timeout, "chrome-use press timed out")
        if self.press_raises is not None:
            raise self.press_raises
        if self.press_error is not None:
            raise self.press_error
        self._submit()

    async def new_chat_in_place(self, timeout: float) -> bool:
        return True

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        self.in_place_opens.append(convo_id)
        if self.in_place_open:
            self.convo = convo_id
        return self.in_place_open

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        return True

    async def ensure_project(self, name: str, timeout: float) -> tuple[str, bool] | None:
        return None

    async def file_into_project(self, convo_id: str, gizmo_id: str, timeout: float) -> bool:
        return True

    async def server_final(self, convo_id: str, timeout: float) -> ServerTurn | None:
        return self.final_turn

    async def dismiss_dialog(self, timeout: float) -> bool:
        return True

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        self.opened.append(url)
        self.opened_profiles.append(profile)
        if "/c/" in url and self.navigation_switches:
            # A navigation to a conversation shows that conversation.
            self.convo = url.rsplit("/c/", 1)[1]

    async def close(self, timeout: float) -> None:
        return None

    # -- the script ---------------------------------------------------------

    def _submit(self) -> None:
        self._sent = True
        self.user_count += 1
        if not self.reply_on_submit:
            return
        self.assistant_count += 1
        self.atext = self.reply


def _runner(page: FakePage, **kwargs: object) -> TurnRunner:
    """A turn runner over a fake page.

    The poll interval is small but not zero: a poll loop that never yields
    would starve the event loop, and the test that lets a reply arrive while
    the turn is watching would never see it.
    """
    conversation = Conversation(page)  # type: ignore[arg-type]
    return TurnRunner(
        page,  # type: ignore[arg-type]
        conversation,
        poll_interval=0.01,
        **kwargs,  # type: ignore[arg-type]
    )


def test_a_turn_submits_the_message_and_returns_the_reply() -> None:
    page = FakePage()
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert runner.submitted is True
    assert page.text == "hello"
    assert page.presses == 1


def test_an_ambiguous_submit_is_typed_and_never_retried() -> None:
    """The prompt may or may not be on the server: it is never resent."""
    page = FakePage()
    page.press_error = AppError(ErrorKind.error, "the page did not answer")
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    assert page.presses == 1


def test_a_failure_before_the_submit_is_retried_once() -> None:
    """The tab can vanish between turns; the conversation is still on the
    server, so the turn reconnects and tries once more."""
    page = FakePage()
    page.insert_error = AppError(ErrorKind.error, "the composer was gone")
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.inserts == 2
    assert runner.submitted is True


def test_a_drifted_conversation_fails_closed_before_anything_is_typed() -> None:
    page = FakePage(convo="chat-B")
    # Neither the sidebar nor a navigation brings the tab back to our chat.
    page.in_place_open = False
    page.navigation_switches = False
    conversation = Conversation(page)  # type: ignore[arg-type]
    conversation.latch("chat-A")
    runner = TurnRunner(page, conversation, poll_interval=0.01)  # type: ignore[arg-type]

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    message = caught.value.message
    assert "chat-A" in message and "chat-B" in message, message
    assert runner.submitted is False
    assert page.inserts == 0


def test_an_unfinished_turn_yields_no_reply() -> None:
    """The previous turn's text is never scraped as this turn's answer."""
    page = FakePage(
        reply="the previous turn's text",
        assistant_count=1,
        atext="the previous turn's text",
    )
    page.reply_on_submit = False
    runner = _runner(page, options=SendOptions(stable_needed=2, idle_limit=30))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.5))

    assert caught.value.kind is ErrorKind.incomplete
    assert runner.submitted is True


def test_a_quiet_but_generating_reply_is_not_a_timeout() -> None:
    """A page that is generating says so; the turn waits instead of failing."""
    page = FakePage()
    page.reply_on_submit = False
    runner = _runner(page, options=SendOptions(stable_needed=2, idle_limit=30))

    async def drive() -> str:
        task = asyncio.create_task(runner.run("hello", budget=30.0))
        await asyncio.sleep(0.05)
        # The reply arrives while the turn is still watching the page.
        page.assistant_count += 1
        page.atext = page.reply
        return await task

    reply = asyncio.run(drive())

    assert reply == "the reply"
    assert runner.submitted is True


# ---------------------------------------------------------------------------
# The submit ladder, once Enter has been pressed
# ---------------------------------------------------------------------------


def test_a_failure_after_enter_is_an_ambiguous_submit() -> None:
    """Whatever went wrong after Enter, the prompt may be on the server: the
    turn is typed as an ambiguous submit and the prompt is never resent."""
    page = FakePage()
    page.user_turns_raises = RuntimeError("the page went away")
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    assert page.presses == 1


def test_a_failure_after_enter_is_never_retried() -> None:
    """An ambiguous submit is not retried — the prompt may already be there."""
    page = FakePage()
    page.user_turns_raises = RuntimeError("the page went away")
    runner = _runner(page)

    with pytest.raises(AppError):
        asyncio.run(runner.run("hello", budget=30.0))

    assert page.presses == 1
    assert page.inserts == 1


# ---------------------------------------------------------------------------
# The cancel
# ---------------------------------------------------------------------------


def test_a_cancel_stops_the_reply_of_our_own_conversation() -> None:
    """The stop button is pressed when the tab provably shows our chat, and
    the cancel is reported as `cancelled` only once the record confirms it."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    page.final_turn = ServerTurn(done=True, text="half a reply", finish="interrupted")
    conversation = Conversation(page)  # type: ignore[arg-type]
    conversation.latch("chat-1")
    runner = TurnRunner(  # type: ignore[arg-type]
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: True,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled
    assert caught.value.submitted is Submitted.yes
    assert page.stops == 1


def test_a_cancel_never_stops_a_reply_that_is_not_ours() -> None:
    """The conversation has no id yet, so the tab cannot be proven to be
    showing ours: the stop button is left alone."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    conversation = Conversation(page)  # type: ignore[arg-type]
    runner = TurnRunner(  # type: ignore[arg-type]
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: True,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancel_requested
    assert caught.value.submitted is Submitted.yes
    assert page.stops == 0
    # The id on the tab is not latched: it is not ours to claim.
    assert conversation.convo_id is None


def test_a_cancel_on_a_drifted_tab_does_not_stop_the_other_reply() -> None:
    """The tab moved to another chat while the turn was running: pressing
    stop there would stop somebody else's reply."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False

    def after_submit(reads: int) -> PageState:
        page.convo = "chat-B"
        return PageState(convo="chat-B", user_count=1)

    page.after_submit = after_submit
    conversation = Conversation(page)  # type: ignore[arg-type]
    conversation.latch("chat-1")
    runner = TurnRunner(  # type: ignore[arg-type]
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: True,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancel_requested
    assert page.stops == 0


# ---------------------------------------------------------------------------
# The reconnect
# ---------------------------------------------------------------------------


def test_a_drifted_tab_is_steered_back_through_the_sidebar() -> None:
    """The app's own link is the cheap way back: no navigation, no reload."""
    page = FakePage(convo="chat-B")
    page.in_place_open = True
    conversation = Conversation(page)  # type: ignore[arg-type]
    conversation.latch("chat-A")

    asyncio.run(conversation.verify(Deadline.in_seconds(30.0)))

    assert page.in_place_opens == ["chat-A"]
    assert page.opened == []


def test_a_drifted_tab_falls_back_to_a_navigation() -> None:
    """When the sidebar does not work, the conversation is opened by URL."""
    page = FakePage(convo="chat-B")
    page.in_place_open = False
    conversation = Conversation(page)  # type: ignore[arg-type]
    conversation.latch("chat-A")

    asyncio.run(conversation.verify(Deadline.in_seconds(30.0)))

    assert page.opened == ["https://chatgpt.com/c/chat-A"]
    assert page.opened_profiles == [None]


def test_a_lost_tab_is_reattached_and_the_turn_continues_without_resending() -> None:
    """The tab was replaced while the reply was generating: the conversation
    is reopened and the turn keeps observing — the prompt is never sent
    twice."""
    page = FakePage(convo="chat-1")
    page.in_place_open = True
    page.reply_on_submit = False

    def after_submit(reads: int) -> PageState:
        if reads <= 2:
            return PageState(convo="chat-1", user_count=1)
        if reads <= 5:
            # The tab is showing another chat: our view of the turn is lost.
            return PageState(convo="chat-other", user_count=1)
        # The tab is back, and the reply is there.
        return PageState(convo="chat-1", user_count=1, assistant_count=1, atext="the reply")

    page.after_submit = after_submit
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.presses == 1
    assert page.inserts == 1
    assert page.in_place_opens == ["chat-1"]
    assert page.opened == []


# ---------------------------------------------------------------------------
# The turn's deadline
# ---------------------------------------------------------------------------


def test_the_turns_operations_share_one_budget() -> None:
    """Every operation of a turn gets what is left of the turn's budget, not
    the budget itself: the Rust reference hands out the whole budget again
    for every operation, and a turn can overrun it several times over."""
    page = FakePage()
    runner = _runner(page)

    asyncio.run(runner.run("hello", budget=5.0))

    assert page.timeouts
    assert max(page.timeouts) <= 5.0
    # The last operation was given less than the first one: the budget ran
    # down while the turn was working.
    assert page.timeouts[-1] < page.timeouts[0]


def test_a_turn_with_no_budget_left_never_types_anything() -> None:
    """The budget was gone before the turn started: nothing is typed, and the
    run is a timeout."""
    page = FakePage()
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.0))

    assert caught.value.kind is ErrorKind.timeout
    assert runner.submitted is False
    assert page.inserts == 0
    assert page.presses == 0


def test_a_budget_that_runs_out_while_typing_sends_nothing() -> None:
    """The budget ran out before Enter was pressed: nothing was sent, so this
    is a timeout and not an ambiguous submit."""
    page = FakePage()
    page.insert_delay = 0.2
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.05))

    assert caught.value.kind is ErrorKind.timeout
    assert runner.submitted is False
    assert page.presses == 0


def test_a_budget_that_runs_out_after_enter_is_an_ambiguous_submit() -> None:
    """The prompt may or may not be on the server: the submit stays unknown,
    and the kind of the failure is kept."""
    page = FakePage()
    page.press_delay = 0.2
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.05))

    assert caught.value.kind is ErrorKind.timeout
    assert caught.value.submitted is Submitted.unknown
    assert page.presses == 1


def test_a_budget_that_runs_out_while_watching_the_reply_is_incomplete() -> None:
    """The prompt was sent, so the turn cannot say "not sent": it is
    incomplete."""
    page = FakePage()
    page.hang_after_submit = 5.0
    runner = _runner(page)

    started = time.monotonic()
    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.2))
    elapsed = time.monotonic() - started

    assert caught.value.kind is ErrorKind.incomplete
    assert runner.submitted is True
    assert elapsed < 2.0, "the turn waited for a budget it no longer had"
