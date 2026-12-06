"""The findings of the twelfth review round of PR #48.

Two things are checked here, all offline:

- a quote that ends a sentence is prose, not the answer: `The word
  "status".` ends with a quote and offers no value;
- a pid is not an identity: the receipt carries the creation time of its
  owner, so a pid that the operating system gave to another run is not the
  owner, and a cancel never signals it.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import psutil
import pytest

from chatgpt_use.application import lifecycle
from chatgpt_use.domain.errors import RequestStatus, Submitted
from chatgpt_use.domain.models import OwnerState, Receipt, ReceiptState
from chatgpt_use.infrastructure import process as process_module
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.receipts import ReceiptStore

#: When the fake process started.
STARTED = 1_700_000_000.5


class FakeChannel:
    """A session for `cancel`: no browser, no prompt."""

    def __init__(self) -> None:
        self.stopped: list[str] = []
        self.timeout = 30.0

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        return "the answer"

    async def cancel_pinned(self, conversation_id: str, *, budget: float):
        self.stopped.append(conversation_id)
        from chatgpt_use.domain.models import CommandOutcome

        return CommandOutcome(status=RequestStatus.already_finished, extra={"outcome": "completed"})


@pytest.fixture()
def store(tmp_path: Path) -> ReceiptStore:
    return ReceiptStore(Paths(home=tmp_path))


class FakeOwner:
    """One entry of the process table: our own program, started at a time."""

    def __init__(self, *, started: float = STARTED) -> None:
        self._started = started

    def status(self) -> str:
        return psutil.STATUS_RUNNING

    def cmdline(self) -> list[str]:
        return ["chatgpt-use", "ask"]

    def name(self) -> str:
        return "chatgpt-use"

    def create_time(self) -> float:
        return self._started


def _given_process(monkeypatch: pytest.MonkeyPatch, process: object | None) -> None:
    """Put `process` in the process table under every pid."""

    def lookup(_pid: int) -> Any:
        if process is None:
            raise psutil.NoSuchProcess(1)
        return process

    monkeypatch.setattr(process_module, "_lookup", lookup)


# ---------------------------------------------------------------------------
# a quote that ends a sentence is prose
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        'The word "status".',
        'The value is "pending".',
        'The word "status"!',
        'The word "status"?',
        'The count is "42".',
        'the answer is "ok"',
    ],
)
def test_a_quote_that_ends_a_sentence_is_not_an_answer(reply: str) -> None:
    """Ending the reply is not a context: the sentence says what it says.

    The string sits at the end of the reply, so the old rule took it for the
    answer — but `The word "status".` names a word and answers nothing
    (PR #48 review, round twelve, finding 1).
    """
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value(reply)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('"ok"', "ok"),
        ('Result: "ok"', "ok"),
        ('name: "ok"', "ok"),
        ('Answer: "ok"', "ok"),
        ('Here it is:\n"ok"', "ok"),
        ('Result: "42"', "42"),
    ],
)
def test_a_string_that_stands_as_the_answer_is_taken(reply: str, expected: object) -> None:
    """The surroundings say which string the reply offers as its answer."""
    from chatgpt_use.domain.structured import extract_value

    assert extract_value(reply) == expected


def test_a_number_in_a_refused_quote_is_not_an_answer() -> None:
    """`The count is "42".` names a number inside a quote: it offers none."""
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value('The count is "42".')


def test_a_number_in_prose_is_still_not_an_answer() -> None:
    """The rule that a number in a sentence is prose still holds."""
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value("3 credits left")


# ---------------------------------------------------------------------------
# a pid is not an identity
# ---------------------------------------------------------------------------


def test_a_cancel_does_not_signal_a_pid_that_was_reused(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next run of the same program got the pid of the run before it.

    The owner is gone, so the conversation is stopped from here — and the
    process that happens to run under that pid is never signalled
    (PR #48 review, round twelve, finding 2).
    """
    from chatgpt_use.infrastructure.process import owner_state

    _given_process(monkeypatch, FakeOwner(started=STARTED + 60))
    assert owner_state(4242, STARTED) is OwnerState.finished

    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=4242,
            extra={"owner_create_time": STARTED},
        )
    )
    signals: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(pid))
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert signals == [], "a process that inherited the pid was signalled"
    assert channel.stopped == ["c-1"]
    assert outcome.request_id == "pr-1"


def test_a_cancel_does_not_signal_an_old_receipts_owner(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt with no creation time cannot prove that the pid is the owner.

    The request is still held — nobody may take one somebody else may be
    working on — but the process under that pid is never signalled.
    """

    _given_process(monkeypatch, FakeOwner())
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=4242,
        )
    )
    signals: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signals.append(pid))
    channel = FakeChannel()
    asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert signals == [], "a process that could not be identified was signalled"
    assert channel.stopped == ["c-1"]


def test_a_receipt_records_the_creation_time_of_its_owner(store: ReceiptStore) -> None:
    """The receipt carries the creation time next to the pid.

    Without it the next run of the program cannot be told from this one
    (PR #48 review, round twelve, finding 2).
    """
    from chatgpt_use.infrastructure.receipts import OWNER_CREATE_TIME

    store.claim("pr-1")
    receipt = store.load("pr-1")
    assert receipt is not None
    started = receipt.extra.get(OWNER_CREATE_TIME)
    assert isinstance(started, float)
    now = process_module.self_create_time()
    assert now is not None
    assert abs(started - now) < 1.0
