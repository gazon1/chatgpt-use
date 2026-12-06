"""The findings of the tenth review round.

Offline, and about the two things the round named that are not about the
browser:

- a request that was cancelled released the name lock while the write of
  the conversation id was still running, so the next request of that name
  could read a mapping that was not on the disk yet -- and create a second
  conversation;
- the receipt of a submit cannot prove that OUR press caused the turn it
  found, and the composer is what says that it did not.
"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import AbstractContextManager as ContextManager

import pytest

from chatgpt_use.application.use_cases import (
    _named_lock,
    _save_in_background,
    _Writes,
)


class FakeRecord:
    """The mapping the write produced."""

    def __init__(self, conversation_id: str) -> None:
        self.name = "the name"
        self.conversation_id = conversation_id


class SlowConversation:
    """A named conversation whose write takes a while, like a slow disk."""

    def __init__(self) -> None:
        self.writes: list[str] = []
        self.done = False
        self.threads: list[int] = []

    def load(self) -> None:
        return None

    def ensure(self, conversation_id: str) -> FakeRecord:
        self.threads.append(threading.get_ident())
        time.sleep(0.2)
        self.writes.append(conversation_id)
        self.done = True
        return FakeRecord(conversation_id)


class FakeRepository:
    """A repository whose lock says when it was released."""

    def __init__(self, convo: SlowConversation) -> None:
        self.convo = convo
        self.released = False
        self.released_after_write = False

    def locked(
        self, name: str, *, timeout: float | None = None
    ) -> ContextManager[SlowConversation]:
        repository = self

        class Lock:
            def __enter__(self) -> SlowConversation:
                return repository.convo

            def __exit__(self, *exc: object) -> None:
                repository.released = True
                repository.released_after_write = repository.convo.done

        return Lock()


def test_a_cancelled_write_is_waited_for_all_the_same() -> None:
    """A cancelled request still lets its write finish.

    The cancellation is not swallowed: it is raised again after the write is
    over. The write is not left in the background, because the name may not
    be released while the mapping is not on the disk.
    """

    async def run() -> None:
        convo = SlowConversation()
        writes = _Writes()
        writes.add(_save_in_background(convo, "c-1"))
        waiter = asyncio.create_task(writes.wait())
        await asyncio.sleep(0.05)
        assert not waiter.done(), "the wait ended before the write did"
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        # The write finished all the same: the cancellation did not leave it
        # in the background.
        assert convo.writes == ["c-1"]

    asyncio.run(run())


def test_the_name_lock_is_released_after_the_write_of_the_id() -> None:
    """The lock covers the whole lifecycle of the name.

    The write of the id is part of it: a lock that is released while the
    write is still running lets the next request of that name read a mapping
    that is not on the disk yet.
    """

    async def run() -> None:
        convo = SlowConversation()
        repository = FakeRepository(convo)
        writes = _Writes()
        writes.add(_save_in_background(convo, "c-1"))
        async with _named_lock(repository, "the name", 5.0, writes):
            await asyncio.sleep(0.05)
        assert repository.released
        assert repository.released_after_write, "the lock was released before the write"

    asyncio.run(run())


def test_a_cancelled_request_releases_the_name_after_its_write() -> None:
    """A cancelled request does not release the name before its write.

    The request is cancelled while the write of the id is running. The name
    is released only when the write is over -- the next request of that name
    must not find a mapping that is not there yet.
    """

    async def run() -> None:
        convo = SlowConversation()
        repository = FakeRepository(convo)
        writes = _Writes()
        writes.add(_save_in_background(convo, "c-1"))

        async def body() -> None:
            async with _named_lock(repository, "the name", 5.0, writes):
                await asyncio.sleep(30)

        task = asyncio.create_task(body())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert repository.released, "the name was never released"
        assert repository.released_after_write, "the name was released before the write"
        assert convo.writes == ["c-1"]

    asyncio.run(run())


def test_the_write_of_the_id_runs_off_the_loop() -> None:
    """The write is a worker thread, and the loop keeps turning."""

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
            await asyncio.sleep(0.05)
            assert ticks > 0, "the event loop did not move while the disk was busy"
            await pending
        finally:
            ticker.cancel()
        assert convo.threads and convo.threads[0] != loop_thread, "the write ran on the loop"

    asyncio.run(run())
