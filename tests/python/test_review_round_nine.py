"""The findings of the ninth review round.

Offline, and about the two things the round named:

- the write of the named conversation's id ran on the event loop, so a
  disk that was busy for a moment stopped every other request the loop was
  serving;
- the receipt of a submit cannot prove that OUR Enter caused the turn it
  found -- and the code has to say so rather than pretend otherwise.
"""

from __future__ import annotations

import asyncio
import threading
import time

from chatgpt_use.application.use_cases import _save_in_background, _Saved, _saved_or_failed
from chatgpt_use.domain.errors import ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import CommandOutcome, ErrorInfo


class SlowConversation:
    """A named conversation whose write takes a while, like a slow disk."""

    def __init__(self, *, fails: bool = False) -> None:
        self.fails = fails
        self.writes: list[str] = []
        self.threads: list[int] = []

    def ensure(self, conversation_id: str) -> object:
        self.threads.append(threading.get_ident())
        time.sleep(0.2)
        self.writes.append(conversation_id)
        if self.fails:
            raise OSError("the disk is busy")
        return object()


def test_the_write_of_the_id_does_not_stop_the_event_loop() -> None:
    """A file write with an fsync in it belongs to a worker thread.

    The write of the id happens when the conversation latches, and it can
    take a while: the disk is busy. A server that serves other requests
    must keep serving them while it waits -- so the write runs in a worker
    thread, and the event loop keeps turning (review, round nine).
    """

    async def run() -> None:
        convo = SlowConversation()
        loop_thread = threading.get_ident()
        ticks = 0

        async def tick() -> None:
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        ticker = asyncio.create_task(tick())
        try:
            pending = _save_in_background(convo, "c-1")
            # The write is running, and the loop is running with it.
            await asyncio.sleep(0.05)
            assert ticks > 0, "the event loop did not move while the disk was busy"
            assert not pending.done(), "the write finished before the disk was slow"
            await pending
        finally:
            ticker.cancel()

        assert convo.writes == ["c-1"]
        assert convo.threads and convo.threads[0] != loop_thread, "the write ran on the loop"

    asyncio.run(run())


def test_a_write_that_failed_still_reaches_the_outcome() -> None:
    """The outcome waits for the write, and a failed write is reported.

    The write is not fire-and-forget: the run that created the conversation
    has to hear that the name was not saved, or the next run of that name
    creates a second conversation and nobody was told.
    """

    async def run() -> CommandOutcome:
        convo = SlowConversation(fails=True)
        saved = _Saved()
        saved.conversation_id = "c-1"
        saved.writes.add(_save_in_background(convo, "c-1"))
        outcome = CommandOutcome(
            status=RequestStatus.completed,
            text="the review",
        )
        return await _saved_or_failed(outcome, convo, saved, "the name", lambda _line: None)

    outcome = asyncio.run(run())

    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "could not be saved" in outcome.error.message
    # The prompt WAS sent: the review itself worked, and only the local
    # binding to the name was lost.
    assert outcome.error.submitted is Submitted.yes
    assert outcome.error.kind is ErrorKind.error


def test_a_write_that_worked_leaves_the_outcome_alone() -> None:
    """A save that worked is not a failure of the run."""

    async def run() -> tuple[CommandOutcome, SlowConversation]:
        convo = SlowConversation()
        saved = _Saved()
        saved.conversation_id = "c-1"
        saved.writes.add(_save_in_background(convo, "c-1"))
        outcome = CommandOutcome(
            status=RequestStatus.completed,
            text="the review",
        )
        return await _saved_or_failed(outcome, convo, saved, "the name", lambda _line: None), convo

    outcome, convo = asyncio.run(run())

    assert outcome.status is RequestStatus.completed
    assert outcome.error is None
    # The write happened, once, for the id we asked for.
    assert convo.writes == ["c-1"]


def test_the_error_of_a_failed_outcome_is_kept() -> None:
    """A review that failed for its own reason keeps its own answer."""

    async def run() -> CommandOutcome:
        convo = SlowConversation(fails=True)
        saved = _Saved()
        saved.conversation_id = "c-1"
        saved.writes.add(_save_in_background(convo, "c-1"))
        outcome = CommandOutcome(
            status=RequestStatus.failed,
            text="",
            error=ErrorInfo(
                kind=ErrorKind.timeout,
                message="the turn ran out of time",
                submitted=Submitted.no,
            ),
        )
        return await _saved_or_failed(outcome, convo, saved, "the name", lambda _line: None)

    outcome = asyncio.run(run())

    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "the turn ran out of time" in outcome.error.message
    assert "could not be saved" in outcome.error.message
    # The review said the prompt was not sent; the save does not say
    # otherwise.
    assert outcome.error.submitted is Submitted.no
