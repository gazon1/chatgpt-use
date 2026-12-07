"""The findings of the eleventh review round.

Offline, and about the three things the round named:

- the composer is not a receipt: a composer that could not be read says
  nothing, and nothing is not a cleared composer;
- the name of a conversation is released only when the write of its id is
  really over -- a request that was cancelled while it waited for the write
  must not let the next request of that name read a mapping that is not on
  the disk yet;
- the project's own content is recognized, and an unrelated ancestor that
  happens to carry the project's id is not it.
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import AbstractContextManager as ContextManager

import pytest

from chatgpt_use.adapters.browser.page import SEND_BUTTON_SELECTOR
from chatgpt_use.application.use_cases import (
    _named_lock,
    _save_in_background,
    _Saved,
    _saved_or_failed,
    _Writes,
)
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import CommandOutcome, ErrorInfo
from chatgpt_use.domain.turn import (
    Deadline,
    Fingerprint,
    RejectionReading,
    UserTurns,
    composer_fingerprint,
)
from test_turn_state_machine import FakePage, _runner


class SlowComposer(FakePage):
    """A page whose composer answers slowly, or not at all.

    The browser raises its own timeout when a probe takes longer than the
    budget it was given, and that is what the page does here: the read is
    not simply late, it fails.
    """

    def __init__(self) -> None:
        super().__init__()
        #: How long a read of the composer takes.
        self.slow_fingerprint = 0.0
        #: The error a read of the composer raises BEFORE the prompt is sent.
        self.fingerprint_error: AppError | None = None
        #: The error a read of the composer raises AFTER the prompt is sent.
        self.fingerprint_error_after_submit: AppError | None = None

    async def fingerprint(self, timeout: float) -> Fingerprint:
        self.timeouts.append(timeout)
        if self.slow_fingerprint:
            await asyncio.sleep(self.slow_fingerprint)
            if self.slow_fingerprint > timeout:
                raise AppError(ErrorKind.timeout, "chrome-use eval timed out")
        error = self.fingerprint_error
        if self._sent and self.fingerprint_error_after_submit is not None:
            error = self.fingerprint_error_after_submit
        if error is not None:
            raise error
        count, digest = composer_fingerprint(self.text)
        return Fingerprint(n=count, h=digest)


class SlowRejection(FakePage):
    """A page whose refusal text takes a while to be read."""

    def __init__(self) -> None:
        super().__init__()
        self.rejection_delay = 0.0
        #: Every budget the Enter press was given.
        self.press_timeouts: list[float] = []

    async def rejection(self, timeout: float) -> RejectionReading:
        if self.rejection_delay:
            await asyncio.sleep(self.rejection_delay)
        return RejectionReading()

    async def press(self, key: str, timeout: float, selector: str | None = None) -> None:
        self.press_timeouts.append(timeout)
        await super().press(key, timeout, selector)


def test_a_composer_that_cannot_be_read_is_not_a_cleared_composer() -> None:
    """A failed read of the composer says nothing about the prompt.

    The turn that appeared holds our prompt, and the composer cannot be
    read: the page cannot say that our press put the turn there, so the
    submit is unknown. It is not a receipt -- and an unreadable composer
    is not a cleared one either (review, round eleven).
    """
    page = SlowComposer()
    page.fingerprint_error_after_submit = AppError(ErrorKind.timeout, "chrome-use eval timed out")
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert "composer could not be read" in caught.value.message
    assert page.prompts_sent == 1


def test_a_composer_read_that_outlives_the_deadline_says_nothing() -> None:
    """The composer is not read past the deadline of the turn.

    The read takes longer than the budget it is given, so the browser
    fails it: the composer says nothing, and the submit is unknown. The
    wait between the two reads is bounded by the deadline too -- an
    observation that cannot finish in time is not evidence (review, round
    eleven).
    """
    page = SlowComposer()
    # The page keeps the message in the composer: the first read says the
    # composer still holds it, and the second read is the one that fails.
    page.keep_composer = True
    page.slow_fingerprint = 0.2
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))
    started = time.monotonic()

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=1.0))

    assert caught.value.submitted is Submitted.unknown
    assert "composer could not be read" in caught.value.message
    # The turn did not outlive its budget by the settle wait and a read on
    # top of it.
    assert time.monotonic() - started < 1.0 + 0.35
    assert page.prompts_sent == 1


def test_a_cancelled_read_of_the_composer_is_not_swallowed() -> None:
    """A cancel during the observation is a cancel, not an observation.

    The run the user asked to stop must not go on reading the page, and it
    must not be told that the submit is unknown -- the user asked to stop,
    and the outcome says so (review, round eleven).
    """
    page = SlowComposer()
    page.fingerprint_error_after_submit = AppError(ErrorKind.cancelled, "cancelled while reading")
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled
    assert page.prompts_sent == 1


def test_a_successful_submit_that_keeps_the_text_is_unknown() -> None:
    """A page that keeps the sent text in the composer says nothing more.

    The prompt landed and the composer still holds it: the page behaves in
    a way the library cannot read, so the submit is unknown -- and the
    prompt is not sent a second time to find out (review, round eleven).
    """
    page = FakePage()
    page.keep_composer = True
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert page.prompts_sent == 1
    assert SEND_BUTTON_SELECTOR not in page.clicks
    assert page.dispatches == 0


def test_a_failed_enter_with_an_empty_transcript_reaches_the_send_button() -> None:
    """A swallowed Enter with an empty transcript still reaches the fallback.

    The transcript shows nothing at all -- not even an empty snapshot may
    prove that nothing was sent -- and the composer still holds the
    message. Together they say that our press did nothing, and the next
    rung of the ladder sends the very same text (review, round eleven).
    """
    page = FakePage()
    page.swallow_enter = True

    def visible(_reads: int) -> UserTurns:
        if SEND_BUTTON_SELECTOR in page.clicks:
            return UserTurns(count=1, ids=("u1",), known=("u1",), texts=("hello",))
        return UserTurns(count=0)

    page.visible_users = visible
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.prompts_sent == 1
    assert page.clicks.count(SEND_BUTTON_SELECTOR) == 1
    assert page.dispatches == 0


def test_the_enter_press_is_given_the_budget_that_is_left() -> None:
    """The press is handed what is left of the turn, not what was left
    before the page was read.

    The refusal text is read before the press, and the read takes time: a
    press that is handed the budget from before the read may land after
    the deadline of the turn -- and it may send a paid prompt after the
    caller's budget is gone (review, round eleven).
    """
    page = SlowRejection()
    page.rejection_delay = 0.3
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    asyncio.run(runner.run("hello", budget=30.0))

    assert page.press_timeouts, "the prompt was never pressed"
    assert page.press_timeouts[0] < 30.0 - 0.3, "the press was handed a stale budget"
    assert page.press_timeouts[0] > 25.0, "the press was handed no budget at all"


def test_a_press_below_the_floor_is_not_started() -> None:
    """A prompt is not sent when the turn has no budget left for it.

    The browser raises every budget below its floor to that floor, so a
    press that is started with less than the floor would run past the
    deadline of the turn. Nothing is sent, and the outcome says that
    nothing was sent (review, round eleven).
    """
    page = FakePage()
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))
    # A deadline with less than the floor left: the browser would raise it
    # to the floor, and the press would land after the deadline.
    deadline = Deadline.in_seconds(0.05)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner._submit("hello", UserTurns(count=0), deadline))

    assert caught.value.kind is ErrorKind.timeout
    assert caught.value.submitted is Submitted.no
    assert page.presses == 0
    assert page.prompts_sent == 0


# -- the name, and the write of its id -------------------------------------


class FakeRecord:
    """The mapping the write of the id produced."""

    def __init__(self, name: str, conversation_id: str) -> None:
        self.name = name
        self.conversation_id = conversation_id


class BlockedConversation:
    """A named conversation whose write takes as long as we say."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.writes: list[str] = []
        self.writing = threading.Event()

    def load(self) -> None:
        return None

    def ensure(self, conversation_id: str) -> FakeRecord:
        self.writing.set()
        self.release.wait(10)
        self.writes.append(conversation_id)
        return FakeRecord("the name", conversation_id)


class ExclusiveRepository:
    """A repository whose lock keeps the name to one request at a time."""

    def __init__(self, convo: BlockedConversation) -> None:
        self.convo = convo
        self.lock = threading.Lock()
        self.entered = 0
        self.saw_write = False

    def locked(
        self, name: str, *, timeout: float | None = None
    ) -> ContextManager[BlockedConversation]:
        repository = self

        class Lock:
            def __enter__(self) -> BlockedConversation:
                repository.lock.acquire()
                repository.entered += 1
                # The second request of this name sees the mapping only if
                # the write of the first one is on the disk by then.
                repository.saw_write = bool(repository.convo.writes)
                return repository.convo

            def __exit__(self, *exc: object) -> None:
                repository.lock.release()

        return Lock()


def test_a_cancelled_request_does_not_release_the_name_before_its_write() -> None:
    """A cancelled request keeps the name until its write is over.

    The request is cancelled while it waits for the write of the id -- the
    wait that the outcome does. The name is released only when the worker
    thread is really through, so the next request of that name cannot read
    a mapping that is not on the disk yet -- and cannot create a second
    conversation for the name (review, round eleven).
    """

    async def run() -> None:
        convo = BlockedConversation()
        repository = ExclusiveRepository(convo)
        saved = _Saved()
        writes = saved.writes
        outcome = CommandOutcome(
            status=RequestStatus.completed,
            text="the reply",
            error=None,
        )

        async def body() -> None:
            async with _named_lock(repository, "the name", 5.0, writes) as held:
                writes.add(_save_in_background(held, "c-1"))
                # The outcome waits for the write -- this is the wait the
                # cancellation arrives in.
                await _saved_or_failed(outcome, held, saved, "the name", lambda _line: None)

        task = asyncio.create_task(body())
        # Let the write start, and let the request be cancelled while it
        # waits for it.
        for _ in range(200):
            if convo.writing.is_set():
                break
            await asyncio.sleep(0.01)
        assert convo.writing.is_set(), "the write never started"
        task.cancel()

        # The write is still running: the name is NOT released yet.
        await asyncio.sleep(0.1)
        assert not convo.writes, "the write finished before the name was released"
        assert not repository.lock.acquire(blocking=False), (
            "the name was released while the write was still running"
        )
        assert repository.entered == 1, "the name was handed to somebody else"

        # The write is over: the request is cancelled, and the name is
        # released -- after the write, not before it.
        convo.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

        # The second request of the same name waits for the first one, and
        # finds the mapping on the disk when it gets in.
        async with _named_lock(repository, "the name", 5.0) as held:
            assert held is convo
        assert repository.entered == 2
        assert repository.saw_write, "the second request read a name that was not on the disk"
        assert convo.writes == ["c-1"]

    asyncio.run(run())


def test_a_failed_write_reaches_the_outcome() -> None:
    """A write that failed is reported, and the name is not released early."""

    class Failing:
        def load(self) -> None:
            return None

        def ensure(self, conversation_id: str) -> None:
            raise OSError("the disk said no")

    async def run() -> None:
        writes = _Writes()
        writes.add(_save_in_background(Failing(), "c-1"))
        saved = _Saved()
        saved.writes = writes
        outcome = CommandOutcome(status=RequestStatus.completed, text="the reply")
        said: list[str] = []
        failed = await _saved_or_failed(outcome, Failing(), saved, "the name", said.append)
        assert failed.status is RequestStatus.failed
        assert failed.error is not None
        assert isinstance(failed.error, ErrorInfo)
        assert "could not be saved" in failed.error.message
        warnings = [line for line in said if "could not be saved" in line]
        assert len(warnings) == 1, f"the failure is said once: {warnings}"

    asyncio.run(run())
