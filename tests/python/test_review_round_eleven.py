"""The findings of the eleventh review round of PR #48.

Four things are checked here, all offline:

- the claim a resume takes is a lease: it is given back when the wait ends,
  however it ends (a cancelled task, an exception nobody planned for);
- a cancel never signals a process it could not identify;
- a directory that cannot be synced is an error on POSIX and a platform limit
  only on Windows;
- a quoted word in prose is not the answer, and prose that only looks like
  JSON does not hide the JSON below it.
"""

from __future__ import annotations

import asyncio
import errno
import os
from pathlib import Path

import psutil
import pytest

from chatgpt_use.application import lifecycle
from chatgpt_use.domain.errors import RequestStatus, Submitted
from chatgpt_use.domain.models import Receipt, ReceiptState, ReceiptWriteError
from chatgpt_use.infrastructure import atomic
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.receipts import ReceiptStore


class FakeChannel:
    """A session for `resume` and `cancel`: no browser, no prompt."""

    def __init__(self, *, reply: str = "the answer") -> None:
        self.reply = reply
        self.waited: list[str] = []
        self.stopped: list[str] = []
        self.timeout = 30.0

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        self.waited.append(conversation_id)
        return self.reply

    async def cancel_pinned(self, conversation_id: str, *, budget: float):
        self.stopped.append(conversation_id)
        from chatgpt_use.domain.models import CommandOutcome

        return CommandOutcome(status=RequestStatus.already_finished, extra={"outcome": "completed"})


@pytest.fixture()
def store(tmp_path: Path) -> ReceiptStore:
    return ReceiptStore(Paths(home=tmp_path))


def _resumable(store: ReceiptStore) -> None:
    """A request that was sent, has a conversation, and has no live owner."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=0,
        )
    )


# ---------------------------------------------------------------------------
# the claim is a lease
# ---------------------------------------------------------------------------


def test_a_cancelled_resume_gives_the_claim_back(store: ReceiptStore) -> None:
    """A task nobody awaits any more must not keep the request.

    The receipt stays owned by a process that is gone, and every later
    `resume` reports `busy` for good (PR #48 review, round eleven, finding 5).
    """

    class Blocking(FakeChannel):
        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()

        async def await_reply(self, conversation_id: str, *, budget: float) -> str:
            self.entered.set()
            await asyncio.Event().wait()
            return "never"

    async def run() -> None:
        channel = Blocking()
        task = asyncio.create_task(
            lifecycle.resume("pr-1", receipts=store, channel=channel)  # ty: ignore[invalid-argument-type]
        )
        await channel.entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _resumable(store)
    asyncio.run(run())
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.pid == 0, "the claim was not given back"
    assert receipt.state is ReceiptState.submitted


def test_a_resume_that_dies_gives_the_claim_back(store: ReceiptStore) -> None:
    """An exception nobody planned for ends the wait and the claim alike."""

    class Exploding(FakeChannel):
        async def await_reply(self, conversation_id: str, *, budget: float) -> str:
            raise RuntimeError("the browser went away")

    _resumable(store)
    with pytest.raises(RuntimeError):
        asyncio.run(
            lifecycle.resume("pr-1", receipts=store, channel=Exploding())  # ty: ignore[invalid-argument-type]
        )
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.pid == 0, "the claim was not given back"
    assert receipt.state is ReceiptState.submitted


def test_a_finished_resume_is_not_rolled_back(store: ReceiptStore) -> None:
    """The answer closes the request; the lease must not reopen it."""
    _resumable(store)
    outcome = asyncio.run(
        lifecycle.resume("pr-1", receipts=store, channel=FakeChannel())  # ty: ignore[invalid-argument-type]
    )
    assert outcome.status is RequestStatus.completed
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.completed
    assert receipt.outcome == "completed"


def test_a_failed_rollback_does_not_replace_the_original_error(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever went wrong first still wins.

    The rollback failed too, but the caller has to hear about the failure it
    can act on — the one that ended the wait (PR #48 review, round eleven,
    finding 5).
    """

    class Exploding(FakeChannel):
        async def await_reply(self, conversation_id: str, *, budget: float) -> str:
            raise RuntimeError("the browser went away")

    def boom(request_id: str, *, claimed: Receipt, previous: Receipt) -> None:
        raise ReceiptWriteError("the receipt could not be given back")

    said: list[str] = []
    monkeypatch.setattr(store, "release_resume", boom)
    _resumable(store)
    with pytest.raises(RuntimeError):
        asyncio.run(
            lifecycle.resume(
                "pr-1",
                receipts=store,
                channel=Exploding(),  # ty: ignore[invalid-argument-type]
                say=said.append,
            )
        )
    assert any("could not be saved" in line for line in said), said


def test_a_failed_rollback_after_the_answer_is_only_a_warning(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is still the answer; the state is reported as unreliable."""

    def boom(request_id: str, *, claimed: Receipt, previous: Receipt) -> None:
        raise ReceiptWriteError("the receipt could not be given back")

    said: list[str] = []
    monkeypatch.setattr(store, "release_resume", boom)
    _resumable(store)
    outcome = asyncio.run(
        lifecycle.resume(
            "pr-1",
            receipts=store,
            channel=FakeChannel(),  # ty: ignore[invalid-argument-type]
            say=said.append,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert any("could not be saved" in line for line in said), said


# ---------------------------------------------------------------------------
# cancel never signals a process it could not identify
# ---------------------------------------------------------------------------


def test_a_cancel_does_not_signal_an_unidentified_process(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pid exists, but nobody may say it is ours.

    The conversation is stopped from here instead: a signal to a stranger
    would end somebody else's work (PR #48 review, round eleven, finding 4).
    """
    from chatgpt_use.infrastructure import process as process_module

    def lookup(_pid: int) -> psutil.Process:
        raise psutil.AccessDenied(pid=4242)

    monkeypatch.setattr(process_module, "_lookup", lookup)
    signals: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(pid))
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=4242,
        )
    )
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert signals == [], "an unidentified process was signalled"
    assert channel.stopped == ["c-1"]
    assert outcome.request_id == "pr-1"


def test_an_unidentified_owner_still_looks_live_to_status(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody may take a request somebody else may still be working on."""
    from chatgpt_use.infrastructure import process as process_module

    def lookup(_pid: int) -> psutil.Process:
        raise psutil.AccessDenied(pid=4242)

    monkeypatch.setattr(process_module, "_lookup", lookup)
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=4242,
        )
    )
    outcome = lifecycle.status("pr-1", receipts=store)
    assert outcome.extra is not None
    assert outcome.extra["state"] == "running"


# ---------------------------------------------------------------------------
# a directory that cannot be synced
# ---------------------------------------------------------------------------


def test_a_refused_directory_sync_is_an_error_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On POSIX a directory that refuses to open is a real problem.

    A process may be allowed to rename files in a directory and not allowed to
    read it, and a durable write whose rename was not confirmed did not
    happen (PR #48 review, round eleven, finding 3).
    """

    def denied(_handle: int) -> None:
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(os, "fsync", denied)
    if os.name == "nt":
        pytest.skip("Windows cannot sync a directory at all")
    with pytest.raises(OSError):
        atomic.fsync_dir(tmp_path)


def test_a_directory_sync_failure_is_never_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unix-only: there is no platform where the refusal is expected.

    The test that used to live here pretended `os.name == "nt"` and asserted
    the refusal was tolerated. Windows is not a supported platform, and a
    tolerance path nobody runs is a place for a real failure to hide — so the
    rule is now unconditional: a directory that cannot be synced raises.
    """

    def denied(_handle: int) -> None:
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(os, "fsync", denied)
    with pytest.raises(OSError):
        atomic.fsync_dir(tmp_path)


# ---------------------------------------------------------------------------
# what the extractor takes for an answer
# ---------------------------------------------------------------------------


def test_a_quoted_word_in_prose_is_not_an_answer() -> None:
    """The word "status" is named, not answered."""
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value('The word "status" appears above.')


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('Result: "ok"', "ok"),
        ('name: "ok"', "ok"),
        ('"ok"', "ok"),
    ],
)
def test_a_string_that_stands_as_the_answer_is_taken(reply: str, expected: object) -> None:
    """The surroundings say which string the reply offers as its answer."""
    from chatgpt_use.domain.structured import extract_value

    assert extract_value(reply) == expected


def test_prose_that_only_looks_like_json_does_not_hide_the_json_below_it() -> None:
    """`{"key": something` is prose: the JSON below it is still the answer."""
    from chatgpt_use.domain.structured import extract_value

    reply = 'Here is an example of {"key": something\n{"ok": true}'
    assert extract_value(reply) == {"ok": True}


def test_a_truncated_json_document_hides_what_is_inside_it() -> None:
    """`{"key": 1` is a document that lost its end, not prose."""
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value('{"key": 1\n{"ok": true}')
