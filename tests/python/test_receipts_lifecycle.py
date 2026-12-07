"""The receipts, and the three commands that read them (issue #16).

Everything here is offline: a temporary state directory, fake pages, fake
processes. Nothing opens a browser, and no test spends the user's quota.

The acceptance criteria of #16 are the shape of this file:

- a receipt is written BEFORE anything is sent, and the id cannot be used
  twice (``Duplicate request IDs cannot submit twice``);
- ``status`` answers from the receipt alone, with the owner gone;
- ``resume`` never sends a prompt;
- ``cancel`` distinguishes a confirmed cancel from a request that may not
  have landed.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.application import lifecycle
from chatgpt_use.application.ask import (
    AskInput,
    ContextFile,
    Ports,
    check_images,
    read_context,
)
from chatgpt_use.application.ask import (
    execute as run_ask,
)
from chatgpt_use.application.requests import AskRequest, ResumeRequest
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import (
    CommandOutcome,
    ErrorInfo,
    OwnerState,
    Receipt,
    ReceiptState,
    ReceiptWriteError,
    ResumeStatus,
)
from chatgpt_use.domain.reduction import PromptRejectedTooLong
from chatgpt_use.domain.turn import Deadline
from chatgpt_use.infrastructure import receipts as receipts_module
from chatgpt_use.infrastructure.atomic import write_atomic
from chatgpt_use.infrastructure.ledger import Ledger
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.receipts import ReceiptStore


def _unused_init(request: object) -> CommandOutcome:
    """`init` is wired into the lifecycle bundle, but never reached here."""
    raise AssertionError("init is not used by this test")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakePrompt:
    """A page that answers from a script and records what it was asked."""

    def __init__(self, *replies: BaseException | str, conversation: str | None = "c-1") -> None:
        self.script = list(replies) or ["the answer"]
        self.sent: list[str] = []
        self.images: list[list[str]] = []
        self._conversation = conversation

    @property
    def timeout(self) -> float:
        return 30.0

    @property
    def conversation_id(self) -> str | None:
        return self._conversation

    async def send(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        self.sent.append(message)
        self.images.append(list(images))
        step = self.script[min(len(self.sent) - 1, len(self.script) - 1)]
        if isinstance(step, BaseException):
            raise step
        return step

    async def send_attempts(
        self,
        messages: AsyncIterator[str],
        *,
        deadline: Deadline | None = None,
        images: Sequence[str] = (),
    ) -> str:
        """The port's contract: one hold, one attempt at a time.

        A fake answers from its script; the real channel holds the shared tab
        across the same sequence.
        """
        payload = await messages.__anext__()
        while True:
            try:
                return await self.send(payload, budget=30.0, images=images)
            except PromptRejectedTooLong:
                payload = await messages.__anext__()


class FakeChannel:
    """A session for `resume` and `cancel`: no browser, no prompt."""

    def __init__(self, *, reply: str = "the answer", stop_error: BaseException | None = None):
        self.reply = reply
        self.stop_error = stop_error
        self.waited: list[str] = []
        self.stopped: list[str] = []
        self.timeout = 30.0

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        self.waited.append(conversation_id)
        return self.reply

    async def cancel_pinned(self, conversation_id: str, *, budget: float) -> CommandOutcome:
        self.stopped.append(conversation_id)
        if self.stop_error is not None:
            raise self.stop_error
        return CommandOutcome(status=RequestStatus.already_finished, extra={"outcome": "completed"})


def alive_nobody(_pid: int) -> bool:
    return False


#: The creation time the fake process table reports.
OWNER_STARTED = 1_700_000_000.5


class RunningProcess:
    """A process table entry that is one of ours."""

    def status(self) -> str:
        return "running"

    def cmdline(self) -> list[str]:
        return ["chatgpt-use", "ask"]

    def name(self) -> str:
        return "chatgpt-use"

    def create_time(self) -> float:
        return OWNER_STARTED


def ours(monkeypatch: pytest.MonkeyPatch, pid: int) -> None:
    """Make `pid` look like one of our own running processes.

    The owner check reads the process table; a test that depends on the name
    of the test runner is a test that breaks when the checkout is renamed.
    """
    import psutil

    from chatgpt_use.infrastructure import process as process_module

    def lookup(wanted: int) -> RunningProcess:
        if wanted != pid:
            raise psutil.NoSuchProcess(wanted)
        return RunningProcess()

    monkeypatch.setattr(process_module, "_lookup", lookup)


def started_at(pid: int) -> float:
    """When that process started, as a receipt records it.

    A pid is not an identity: the receipt carries the creation time next to
    it, so that a later run can tell this process from another one that
    inherited the pid (PR #48 review, round twelve).
    """
    import psutil

    return psutil.Process(pid).create_time()


def owner_extra(pid: int = os.getpid(), **extra: object) -> dict[str, object]:
    """The extra fields of a receipt owned by the process `pid`."""
    return {**extra, "owner_create_time": started_at(pid)}


# ---------------------------------------------------------------------------
# The receipt store
# ---------------------------------------------------------------------------


def test_a_receipt_is_created_before_anything_is_sent(store: ReceiptStore) -> None:
    """Write-before-submit: the claim exists, is `accepted` and unsent."""
    assert store.claim("pr-1")
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.accepted
    assert receipt.submitted is Submitted.no
    assert receipt.pid == os.getpid()
    assert receipt.created_at > 0


def test_an_id_whose_prompt_may_have_landed_cannot_be_claimed_again(store: ReceiptStore) -> None:
    """The acceptance criterion: a duplicate id cannot submit twice."""
    assert store.claim("pr-1")
    store.finish(
        "pr-1", status="completed", submitted=Submitted.yes, error=None, conversation_id="c-1"
    )
    assert not store.claim("pr-1"), "a submitted request must not be sent again"
    assert store.load("pr-1").conversation_id == "c-1"  # ty: ignore[missing-union-attribute]


def test_an_unsent_failure_frees_its_id_and_an_unknown_one_does_not(store: ReceiptStore) -> None:
    """`contract.json` → `receipts.may_send_rule`, through the store."""
    assert store.claim("never")
    store.finish(
        "never",
        status="failed",
        submitted=Submitted.no,
        error=ErrorInfo(kind=ErrorKind.error, message="boom"),
        conversation_id=None,
    )
    assert store.claim("never"), "a failure that certainly sent nothing frees the id"

    assert store.claim("maybe")
    store.finish(
        "maybe",
        status="incomplete",
        submitted=Submitted.unknown,
        error=ErrorInfo(kind=ErrorKind.timeout, message="lost"),
        conversation_id=None,
    )
    assert not store.claim("maybe"), "an unknown submission must never free the id"


def test_a_receipt_is_written_atomically(store: ReceiptStore) -> None:
    """No `.tmp` file survives, and the body round-trips."""
    assert store.claim("pr-1")
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-9",
        )
    )
    leftovers = list(store.paths.requests_dir.glob("*.tmp"))
    assert leftovers == []
    loaded = store.load("pr-1")
    assert loaded is not None
    assert loaded.state is ReceiptState.submitted
    assert loaded.submitted is Submitted.yes


def test_a_submission_is_never_downgraded(store: ReceiptStore) -> None:
    """`submitted: yes` stays `yes`, whatever a later update claims."""
    assert store.claim("pr-1")
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    store.finish(
        "pr-1",
        status="failed",
        submitted=Submitted.no,
        error=ErrorInfo(kind=ErrorKind.error, message="late"),
        conversation_id=None,
    )
    assert store.load("pr-1").submitted is Submitted.yes  # ty: ignore[missing-union-attribute]


def test_a_receipt_keeps_the_fields_it_does_not_type(store: ReceiptStore) -> None:
    """`owner` and `owner_token` are written by the MCP server; the store keeps
    them, so both implementations read the same file."""
    assert store.claim("pr-1", owner="mcp", token="run-7")
    payload = json.loads(store.path("pr-1").read_text(encoding="utf-8"))
    assert payload["owner"] == "mcp"
    assert payload["owner_token"] == "run-7"
    assert payload["request_id"] == "pr-1"


def test_the_rejection_attempts_are_recorded_on_the_one_receipt(store: ReceiptStore) -> None:
    """#33: one logical request id covers every confirmed-rejection retry."""
    assert store.claim("pr-1")
    store.note_attempt("pr-1", 2, 600)
    store.note_attempt("pr-1", 3, 900)
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.extra["attempts"] == 3
    assert receipt.extra["omitted"] == 900


# ---------------------------------------------------------------------------
# ask
# ---------------------------------------------------------------------------


def test_ask_claims_the_receipt_and_closes_it_with_the_reply(store: ReceiptStore) -> None:
    prompt = FakePrompt("the answer")
    outcome = asyncio.run(
        run_ask(
            AskInput(prompt="hello", request_id="pr-1"),
            Ports(prompt=prompt, receipts=store),
        )
    )
    assert outcome.status is RequestStatus.completed
    assert outcome.result == {"text": "the answer"}
    assert outcome.request_id == "pr-1"
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.completed
    assert receipt.submitted is Submitted.yes
    assert receipt.outcome == "completed"
    assert receipt.conversation_id == "c-1"


def test_an_error_before_the_prompt_keeps_the_id_free(store: ReceiptStore) -> None:
    """Nothing was sent, so the receipt says so and the id is free again.

    The other half of the rule: an error AFTER the prompt keeps the id
    taken, because the prompt may be in a conversation.
    """
    prompt = FakePrompt(
        AppError(ErrorKind.not_submitted, "nothing was typed", submitted=Submitted.no)
    )
    outcome = asyncio.run(
        run_ask(
            AskInput(prompt="hello", request_id="pr-1"),
            Ports(prompt=prompt, receipts=store),
        )
    )
    assert outcome.status is RequestStatus.failed
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.failed
    assert receipt.submitted is Submitted.no
    assert store.claim("pr-1"), "an unsent request frees its id"


def test_a_duplicate_request_never_reaches_the_page(store: ReceiptStore) -> None:
    assert store.claim("pr-1")
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    prompt = FakePrompt()
    outcome = asyncio.run(
        run_ask(
            AskInput(prompt="hello", request_id="pr-1"),
            Ports(prompt=prompt, receipts=store),
        )
    )
    assert outcome.status is RequestStatus.duplicate
    assert outcome.error is not None
    assert outcome.error.kind is ErrorKind.duplicate_request
    assert prompt.sent == [], "a duplicate must not type anything"


def test_a_context_file_that_does_not_read_costs_no_turn(store: ReceiptStore) -> None:
    with pytest.raises(AppError) as caught:
        read_context(["/nonexistent/context.txt"])
    assert caught.value.kind is ErrorKind.error
    assert caught.value.submitted is Submitted.no


def test_images_are_checked_before_anything_is_sent(tmp_path: Path) -> None:
    good = tmp_path / "shot.PNG"
    good.write_bytes(b"\x89PNG")
    assert check_images([str(good)]) == (str(good.resolve()),)
    with pytest.raises(AppError):
        check_images([str(tmp_path / "notes.txt")])
    with pytest.raises(AppError):
        check_images([str(tmp_path / "missing.png")])
    with pytest.raises(AppError):
        check_images([str(good)] * 11)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def test_status_answers_from_the_receipt_with_the_owner_gone(store: ReceiptStore) -> None:
    """The acceptance criterion: status works after owner exit, browser or not."""
    assert store.claim("pr-1")
    store.finish(
        "pr-1", status="completed", submitted=Submitted.yes, error=None, conversation_id="c-1234"
    )

    outcome = lifecycle.status("pr-1", receipts=store)

    assert outcome.status is RequestStatus.completed
    assert outcome.exit_code == 0
    fields = json.loads(outcome.text or "{}")
    assert fields["request_id"] == "pr-1"
    assert fields["state"] == "completed"
    assert fields["submitted"] == "yes"
    assert fields["conversation_id"] == "c-1234"
    # It is the receipt's fields, not an envelope.
    assert "status" not in fields


def test_status_of_an_unfinished_receipt_whose_owner_died_is_submission_unknown(
    store: ReceiptStore,
) -> None:
    """A dead owner that never recorded a submission may still have pressed
    Enter: that is `submission_unknown`, never permission to resend."""
    assert store.claim("pr-1")
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.accepted,
            submitted=Submitted.no,
            pid=999_999,
        )
    )
    outcome = lifecycle.status("pr-1", receipts=store)
    fields = json.loads(outcome.text or "{}")
    assert fields["state"] == "submission_unknown"
    assert fields["submitted"] == "unknown"


def test_status_never_touches_the_browser(store: ReceiptStore) -> None:
    """`status` takes no channel: the signature is the guarantee."""
    assert store.claim("pr-1")
    outcome = lifecycle.status("pr-1", receipts=store)
    assert outcome.status is RequestStatus.completed


def test_status_without_a_receipt_fails_on_stderr_with_exit_one(store: ReceiptStore) -> None:
    outcome = lifecycle.status("nobody", receipts=store)
    assert outcome.exit_code == 1
    assert outcome.stderr is not None and outcome.stderr.startswith("error:")
    assert outcome.text is None, "a failure is not a status object"


def test_status_of_an_invalid_id_is_refused(store: ReceiptStore) -> None:
    outcome = lifecycle.status("../etc/passwd", receipts=store)
    assert outcome.exit_code == 1
    assert outcome.stderr is not None


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


def test_resume_never_sends_the_prompt(store: ReceiptStore) -> None:
    """The acceptance criterion: resume observes the existing conversation."""
    assert store.claim("pr-1")
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    channel = FakeChannel(reply="the answer")
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.completed
    assert channel.waited == ["c-1"]
    assert not hasattr(channel, "sent")


def test_resume_of_a_running_request_is_busy_and_attaches_to_nothing(
    store: ReceiptStore,
) -> None:
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=os.getpid(),
            extra=owner_extra(),
        )
    )
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.busy
    assert channel.waited == []
    assert outcome.request_id == "pr-1"


def test_resume_of_a_request_that_was_never_sent_is_left_to_ask(store: ReceiptStore) -> None:
    store._save(Receipt(request_id="pr-1", state=ReceiptState.failed, submitted=Submitted.no))
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.error is not None
    assert outcome.error.kind is ErrorKind.not_submitted
    assert "send it again with ask" in outcome.error.message


def test_resume_without_a_conversation_is_submission_unknown_and_not_resent(
    store: ReceiptStore,
) -> None:
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.unknown,
            conversation_id=None,
        )
    )
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.submission_unknown
    assert outcome.error is not None
    assert outcome.error.kind is ErrorKind.no_conversation
    assert outcome.error.submitted is not Submitted.no


def test_a_failed_reread_never_undoes_a_request(store: ReceiptStore) -> None:
    """A throttled or cancelled re-read does not rewrite a running request."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )

    class Failing(FakeChannel):
        async def await_reply(self, conversation_id: str, *, budget: float) -> str:
            raise AppError(ErrorKind.rate_limited, "too many requests")

    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=Failing()))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.unavailable
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.submitted
    assert receipt.outcome is None


def test_a_completed_request_is_reported_without_a_browser(store: ReceiptStore) -> None:
    """A finished request needs no re-read: no browser, no new owner.

    `resume` of a `completed` receipt reports it and stops there (PR #48
    review, finding 3).
    """
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.completed,
            submitted=Submitted.yes,
            conversation_id="c-1",
            outcome="completed",
            pid=4242,
        )
    )

    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.already_finished
    assert outcome.request_id == "pr-1"
    assert channel.waited == [], "a finished request must not open a browser"
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.completed
    assert receipt.pid == 4242, "the owner of a finished request does not change"


def test_a_successful_resume_finishes_a_failed_request(store: ReceiptStore) -> None:
    """A request that failed while waiting for its answer may still be answered.

    The recovery is allowed for a failure that was only waiting for a reply,
    never for an arbitrary terminal error (PR #48 review, finding 2).
    """
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.failed,
            submitted=Submitted.yes,
            conversation_id="c-1",
            outcome="failed",
            error=ErrorInfo(kind=ErrorKind.timeout, message="the wait timed out"),
        )
    )

    channel = FakeChannel(reply="the answer")
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.completed
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.completed
    assert receipt.submitted is Submitted.yes
    assert receipt.outcome == "completed"
    assert receipt.error is None, "the answer supersedes the failure it waited for"


def test_a_cancelled_request_is_not_resumed(store: ReceiptStore) -> None:
    """A request that was stopped on purpose is over: nothing rewrites it."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.failed,
            submitted=Submitted.yes,
            conversation_id="c-1",
            outcome="cancelled",
            error=ErrorInfo(kind=ErrorKind.cancelled, message="stopped on purpose"),
        )
    )

    channel = FakeChannel(reply="the answer")
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.failed
    assert channel.waited == [], "a request that cannot be resumed opens no browser"
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.failed
    assert receipt.outcome == "cancelled"


@pytest.mark.parametrize(
    ("reply", "outcome_name"),
    [
        ("not json at all", "unparseable"),
        ('{"status": 42}', "schema_violation"),
    ],
)
def test_a_reply_that_failed_processing_still_closes_the_receipt(
    store: ReceiptStore, reply: str, outcome_name: str
) -> None:
    """`schema_violation` and `unparseable` are answers: the prompt was sent.

    The receipt says so in one write — the reply itself is the proof of the
    submission (PR #48 review, finding 1).
    """
    from chatgpt_use.domain.structured import load_schema

    schema = load_schema({"type": "object", "properties": {"status": {"type": "string"}}})
    outcome = asyncio.run(
        run_ask(
            AskInput(prompt="hello", request_id="pr-1", schema=schema),
            Ports(prompt=FakePrompt(reply), receipts=store),
        )
    )
    assert str(outcome.status) == outcome_name
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.completed
    assert receipt.submitted is Submitted.yes
    assert receipt.outcome == outcome_name


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------


def test_a_settled_request_is_reported_not_touched(store: ReceiptStore) -> None:
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.completed,
            submitted=Submitted.yes,
            outcome="completed",
            conversation_id="c-1",
        )
    )
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.already_finished
    assert channel.stopped == [], "a finished conversation must not be touched"


def test_a_cancel_that_the_record_confirms_is_cancelled(store: ReceiptStore) -> None:
    """The acceptance criterion: only a confirmed stop reports `cancelled`."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    channel = FakeChannel(stop_error=AppError(ErrorKind.cancelled, "the record confirms it"))
    outcome = asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.cancelled
    assert channel.stopped == ["c-1"]


def test_a_cancel_the_record_cannot_confirm_is_cancel_requested(store: ReceiptStore) -> None:
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    channel = FakeChannel(
        stop_error=AppError(ErrorKind.cancel_requested, "stop pressed, not confirmed")
    )
    outcome = asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.cancel_requested
    assert outcome.status is not RequestStatus.cancelled


def test_a_request_without_a_conversation_and_a_dead_owner_cannot_be_stopped(
    store: ReceiptStore,
) -> None:
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.unknown,
            conversation_id=None,
        )
    )
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.unknown
    assert outcome.error is not None
    assert outcome.error.kind is ErrorKind.no_conversation


def test_cancel_always_carries_the_request_id(store: ReceiptStore) -> None:
    """`contract.json` → `envelopes.notes`: cancel and resume always name it."""
    outcome = asyncio.run(lifecycle.cancel("missing", receipts=store, channel=FakeChannel()))  # ty: ignore[invalid-argument-type]
    assert outcome.request_id == "missing"


# ---------------------------------------------------------------------------
# The routing rules, offline
# ---------------------------------------------------------------------------


def test_an_mcp_owner_is_asked_through_its_marker_not_signalled(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live `agent-mcp` server holds other requests: a signal would end them."""
    ours(monkeypatch, os.getpid())
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=os.getpid(),
            extra={"owner": "mcp", "owner_token": "run-7", "owner_create_time": OWNER_STARTED},
        )
    )
    from chatgpt_use.domain.lifecycle import CancelRoute, cancel_route

    receipt = store.load("pr-1")
    assert receipt is not None
    assert cancel_route(receipt, store.owner(receipt)) is CancelRoute.marker
    assert store.cancel_marker("pr-1", "run-7").name == "pr-1.run-7.cancel"


def test_a_cli_owner_takes_the_signal_and_a_dead_one_is_attached(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chatgpt_use.domain.lifecycle import CancelRoute, cancel_route

    ours(monkeypatch, os.getpid())

    live = Receipt(
        request_id="pr-1",
        state=ReceiptState.submitted,
        submitted=Submitted.yes,
        conversation_id="c-1",
        pid=os.getpid(),
        extra={"owner_create_time": OWNER_STARTED},
    )
    dead = Receipt(
        request_id="pr-1",
        state=ReceiptState.submitted,
        submitted=Submitted.yes,
        conversation_id="c-1",
        pid=999_999,
    )
    assert cancel_route(live, store.owner(live)) is CancelRoute.signal
    assert cancel_route(dead, store.owner(dead)) is CancelRoute.attach


def test_one_cancel_does_not_stop_another_request(store: ReceiptStore) -> None:
    """Cancellation is per request: the other receipts are untouched."""
    for name in ("pr-1", "pr-2"):
        store._save(
            Receipt(
                request_id=name,
                state=ReceiptState.submitted,
                submitted=Submitted.yes,
                conversation_id=f"c-{name}",
            )
        )
    channel = FakeChannel()
    asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert channel.stopped == ["c-pr-1"]
    other = store.load("pr-2")
    assert other is not None
    assert other.state is ReceiptState.submitted


# ---------------------------------------------------------------------------
# The envelopes, against the contract
# ---------------------------------------------------------------------------


CONTRACT = json.loads(
    (Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json").read_text(
        encoding="utf-8"
    )
)


def test_the_status_shape_is_the_contract_shape(store: ReceiptStore) -> None:
    receipt = Receipt(
        request_id="pr-42",
        state=ReceiptState.completed,
        submitted=Submitted.yes,
        conversation_id="c-1234",
        outcome="completed",
        created_at=1_700_000_000,
        updated_at=1_700_000_001,
    )
    from chatgpt_use.domain.lifecycle import status_json

    assert status_json(receipt, OwnerState.alive) == CONTRACT["envelopes"]["status"]


def test_the_cancel_envelopes_match_the_contract() -> None:
    """Every fixed example of the contract is reproduced by the code."""
    from chatgpt_use.domain.lifecycle import finished

    for name, expected in CONTRACT["envelopes"]["cancel"].items():
        if name in ("invalid_id", "no_conversation"):
            continue
        receipt = Receipt(
            request_id="pr-42",
            state=ReceiptState.completed,
            submitted=Submitted(str(expected["submitted"])),
            outcome=expected["outcome"],
        )
        assert finished(receipt).to_json() == expected, name


def test_the_cancel_without_a_conversation_envelope_is_the_contract_envelope(
    store: ReceiptStore,
) -> None:
    """A dead owner with no recorded chat: nothing to stop, and it says so."""
    expected = CONTRACT["envelopes"]["cancel"]["no_conversation"]
    store._save(
        Receipt(
            request_id="pr-42",
            state=ReceiptState.submitted,
            submitted=Submitted.unknown,
            conversation_id=None,
        )
    )
    outcome = asyncio.run(lifecycle.cancel("pr-42", receipts=store, channel=FakeChannel()))  # ty: ignore[invalid-argument-type]
    # `contract.json` → `envelopes.notes`: cancel ALWAYS carries `request_id`,
    # so the example is the envelope before the id is stamped on it.
    assert outcome.to_json() == {**expected, "request_id": "pr-42"}


def test_the_resume_envelopes_match_the_contract(store: ReceiptStore) -> None:
    """`resume` reproduces the contract's four fixed examples."""
    from chatgpt_use.domain.lifecycle import resume_plan

    resume = CONTRACT["envelopes"]["resume"]

    never_sent = Receipt(request_id="pr-42", state=ReceiptState.failed, submitted=Submitted.no)
    planned = resume_plan(never_sent, OwnerState.finished)
    assert isinstance(planned, CommandOutcome)
    assert planned.to_json() == resume["not_submitted"]

    # The contract's example is a `detached` receipt whose submission was never
    # recorded: `submitted` stays `unknown`, which is what forbids a resend.
    detached = Receipt(
        request_id="pr-42", state=ReceiptState.submitted, submitted=Submitted.unknown
    )
    planned = resume_plan(detached, OwnerState.finished)
    assert isinstance(planned, CommandOutcome)
    assert planned.to_json() == resume["no_conversation"]

    running = Receipt(
        request_id="pr-42",
        state=ReceiptState.submitted,
        submitted=Submitted.no,
        conversation_id="c-1234",
        pid=123,
    )
    planned = resume_plan(running, OwnerState.alive)
    assert isinstance(planned, CommandOutcome)
    assert planned.to_json() == resume["busy"]

    done = FakeChannel(reply="the answer")
    store._save(
        Receipt(
            request_id="pr-42",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1234",
        )
    )
    outcome = asyncio.run(lifecycle.resume("pr-42", receipts=store, channel=done))  # ty: ignore[invalid-argument-type]
    assert outcome.to_json() == resume["completed"]


def test_the_ask_output_schema_envelopes_are_the_contract_envelopes() -> None:
    """`schema_violation`, `unparseable` and `completed` have the contract shape."""
    from chatgpt_use.application.ask import envelope_for
    from chatgpt_use.domain.structured import load_schema

    schema = load_schema({"type": "object", "properties": {"status": {"type": "string"}}})
    envelopes = CONTRACT["envelopes"]["ask_output_schema"]

    ok = envelope_for('{"status": "ok"}', schema)
    assert ok.to_json() == envelopes["completed"]

    unparseable = envelope_for("not json at all", schema)
    assert unparseable.to_json() == envelopes["unparseable"]

    violation = envelope_for(
        CONTRACT["envelopes"]["ask_output_schema"]["schema_violation"]["raw"], schema
    )
    built = violation.to_json()
    assert built["status"] == envelopes["schema_violation"]["status"]
    assert built["result"] == envelopes["schema_violation"]["result"]
    assert built["raw"] == envelopes["schema_violation"]["raw"]
    assert built["errors"][0]["path"] == envelopes["schema_violation"]["errors"][0]["path"]


# ---------------------------------------------------------------------------
# The CLI contract: stdout is machine-readable, diagnostics are not
# ---------------------------------------------------------------------------


def test_status_prints_its_object_and_a_failure_on_stderr(tmp_path: Path) -> None:
    """`contract.json` → `envelopes.notes`: `status` prints the receipt's
    fields, and a failure is `error: …` on stderr with exit 1 — never an
    envelope on stdout that a caller would mistake for a status."""
    from typer.testing import CliRunner

    from chatgpt_use import cli
    from chatgpt_use.application.use_cases import LifecyclePorts, Ports
    from chatgpt_use.composition import Runtime
    from chatgpt_use.infrastructure.upgrade import SystemUpgrade

    store = ReceiptStore(Paths(home=tmp_path))
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.completed,
            submitted=Submitted.yes,
            conversation_id="c-1",
            outcome="completed",
        )
    )

    async def run(request: object) -> CommandOutcome:
        from chatgpt_use.application.use_cases import execute

        return await execute(
            request,  # ty: ignore[invalid-argument-type]
            channel=lambda _options, **_kw: pytest.fail("status must not open the browser"),  # ty: ignore[invalid-argument-type]
            ports=Ports(
                upgrade=SystemUpgrade(),
                lifecycle=LifecyclePorts(receipts=store, init=_unused_init),
            ),
        )

    runner = CliRunner()
    import chatgpt_use.cli as cli_module

    original = cli_module.build_runtime
    cli_module.build_runtime = lambda: Runtime(execute=run)  # ty: ignore[invalid-assignment]
    try:
        ok = runner.invoke(cli.app, ["status", "pr-1"])
        missing = runner.invoke(cli.app, ["status", "nobody"])
    finally:
        cli_module.build_runtime = original

    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.stdout)["state"] == "completed"
    assert ok.stdout.count("\n") == 1, "exactly one line, like the contract says"

    assert missing.exit_code == 1
    assert missing.stdout.strip() == "", "a status failure is not an envelope"
    assert "no receipt" in missing.stderr


# ---------------------------------------------------------------------------
# Two processes, one id (the acceptance criterion, for real)
# ---------------------------------------------------------------------------

#: A claimer: it tries to claim one id, and reports what it got.
CLAIMER = r"""
import json, sys
from pathlib import Path
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.receipts import ReceiptStore

store = ReceiptStore(Paths(home=Path(sys.argv[1])))
claimed = store.claim(sys.argv[2])
Path(sys.argv[3]).write_text(json.dumps({"pid": __import__("os").getpid(), "claimed": claimed}))
"""


def test_two_processes_cannot_both_claim_one_id(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A duplicate id cannot submit twice, even when two runs race on it.

    This is a real race: two child processes, started together, claiming the
    same free id. Exactly one may win.
    """
    script = tmp_path / "claimer.py"
    script.write_text(CLAIMER)
    results = [tmp_path / f"result-{index}" for index in range(2)]
    children = [
        child(
            [sys.executable, str(script), str(tmp_path), "pr-race", str(result)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        for result in results
    ]
    for claimer in children:
        claimer.wait(timeout=60)

    claimed = [json.loads(result.read_text())["claimed"] for result in results if result.exists()]
    assert len(claimed) == 2, "both claimers must report"
    assert sum(claimed) == 1, "exactly one process may take the id"


# ---------------------------------------------------------------------------
# PR #48 review regressions
# ---------------------------------------------------------------------------


def test_the_output_schema_instruction_is_part_of_the_message_sent() -> None:
    """#48/1: a model that never sees the schema cannot answer in its shape.

    The instruction is a `required` segment, so it is in the sent text and the
    reducer may never trim it away.
    """
    from chatgpt_use.application.ask import message_for, send_with_reduction
    from chatgpt_use.domain.reduction import reduce_message
    from chatgpt_use.domain.structured import load_schema
    from chatgpt_use.domain.turn import Deadline

    schema = load_schema({"type": "object", "properties": {"status": {"type": "string"}}})
    message = message_for(
        AskInput(
            prompt="tell me",
            schema=schema,
            files=(ContextFile(path="a.txt", text="ctx" * 900),),
        )
    )
    rendered = message.render()
    assert "Answer with exactly one JSON value" in rendered
    assert '"status"' in rendered

    # Trimming context never touches the instruction.
    for attempt in range(1, 5):
        assert (
            "Answer with exactly one JSON value"
            in reduce_message(message, attempt).message.render()
        )

    prompt = FakePrompt("the answer")
    asyncio.run(
        send_with_reduction(
            message, Ports(prompt=prompt, say=lambda _line: None), deadline=Deadline.in_seconds(30)
        )
    )
    assert "Answer with exactly one JSON value" in prompt.sent[0]
    assert '"status"' in prompt.sent[0]


def test_a_corrupt_receipt_never_permits_a_send(store: ReceiptStore) -> None:
    """#48/2: a receipt that will not parse proves nothing, so it is taken."""
    store.claim("pr-1")
    store.path("pr-1").write_text('{"request_id": "pr-1", "state": ', encoding="utf-8")
    assert store.load("pr-1") is None
    assert not store.claim("pr-1"), "an unreadable receipt must fail closed"


def test_a_resume_failure_does_not_make_a_running_request_terminal(store: ReceiptStore) -> None:
    """#48/3: a timeout during the re-read proves nothing about the generation.

    The receipt keeps its state, so `cancel` can still reach the conversation.
    """
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=999_999,  # the owner is gone: only the conversation is left
        )
    )

    class TimingOut(FakeChannel):
        async def await_reply(self, conversation_id: str, *, budget: float) -> str:
            raise AppError(ErrorKind.timeout, "the re-read timed out")

    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=TimingOut()))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.failed

    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.submitted, "a failed re-read is not a failed request"

    # And cancel still tries to stop the original conversation.
    channel = FakeChannel()
    asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert channel.stopped == ["c-1"]


def test_a_confirmed_cancel_of_a_dead_owner_is_recorded(store: ReceiptStore) -> None:
    """#48/7: the CLI and the receipt must not disagree about the outcome."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    channel = FakeChannel(stop_error=AppError(ErrorKind.cancelled, "the record confirms it"))
    outcome = asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.cancelled

    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.outcome == "cancelled"
    # `status` now agrees with the command that just ran.
    fields = json.loads(lifecycle.status("pr-1", receipts=store).text or "{}")
    assert fields["outcome"] == "cancelled"


def test_an_unconfirmed_cancel_is_recorded_as_cancel_requested(store: ReceiptStore) -> None:
    """#48/7: a stop nobody confirmed is not a claim that the request ended."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    channel = FakeChannel(
        stop_error=AppError(ErrorKind.cancel_requested, "stop pressed, not confirmed")
    )
    asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.outcome == "cancel_requested"


def test_an_invalid_schema_is_refused_before_any_browser_turn() -> None:
    """#48/8: a bad schema is a caller error, not a spent page load."""
    from chatgpt_use.domain.structured import load_schema

    for bad in (
        {"type": "not-a-type"},
        {"type": "object", "required": "must-be-a-list"},
        {"properties": {"x": {"type": "nonsense"}}},
    ):
        with pytest.raises(ValueError):
            load_schema(bad)

    with pytest.raises(ValueError) as caught:
        load_schema({"$ref": "https://example.com/schema.json"})
    assert "self-contained" in str(caught.value)


def test_a_good_schema_still_loads() -> None:
    """The validation must not reject what it is meant to accept."""
    from chatgpt_use.domain.structured import load_schema

    schema = load_schema(
        {"type": "object", "properties": {"status": {"enum": ["ok"]}}, "required": ["status"]}
    )
    assert schema.accepts({"status": "ok"})
    assert not schema.accepts({"status": "no"})


def test_ask_holds_the_surface_once_across_a_reduced_retry(tmp_path: Path) -> None:
    """#48/4: the whole `ask`, recovery included, is one hold on the tab.

    The fix has to reach the use case, not just the channel: `ask.execute` must
    drive the attempt sequence through the channel's whole-request path.
    """
    from chatgpt_use.application.ask import ContextFile as _Ctx
    from chatgpt_use.application.channel import Channel
    from chatgpt_use.domain.reduction import PromptRejectedTooLong

    class Surface:
        def __init__(self) -> None:
            self.holds = 0

        async def __aenter__(self) -> Surface:
            self.holds += 1
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    class Turn:
        def __init__(self) -> None:
            self.submitted = False
            self.conversation_id = "c-1"
            self.sent: list[str] = []
            self.timeout = 60.0

        async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
            self.sent.append(message)
            if len(self.sent) == 1:
                raise PromptRejectedTooLong("too long")
            return "the answer"

    class Opener:
        def __init__(self, turn: Turn) -> None:
            self.turn = turn

        async def open(self) -> object:
            class Session:
                def __init__(self, turn: Turn) -> None:
                    self.turn = turn

                async def refresh(self, *_a: object, **_k: object) -> object:
                    raise AssertionError

            return Session(self.turn)

    turn = Turn()
    surface = Surface()
    channel = Channel(surface=surface, opener=Opener(turn), timeout=60.0)  # ty: ignore[invalid-argument-type]

    outcome = asyncio.run(
        run_ask(
            AskInput(
                prompt="do it",
                files=(_Ctx(path="big.txt", text="x" * 6000),),
                request_id="pr-hold",
            ),
            Ports(prompt=channel, receipts=ReceiptStore(Paths(home=tmp_path)), say=lambda _l: None),
        )
    )

    assert outcome.status is RequestStatus.completed
    assert len(turn.sent) == 2, "the retry happened"
    assert surface.holds == 1, "but under one hold on the shared tab"


# ---------------------------------------------------------------------------
# PR #48 review, second round
# ---------------------------------------------------------------------------

#: A resumer: it claims the receipt and reports whether it won ownership.
#: It stays alive until the parent says stop — a resumer that exits right away
#: leaves a dead pid behind, and the next one may take the receipt, which is
#: not the race this test is about.
RESUMER = r"""
import json, sys, time
from pathlib import Path
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.receipts import ReceiptStore
from chatgpt_use.domain.models import ResumeStatus

store = ReceiptStore(Paths(home=Path(sys.argv[1])))
claim = store.claim_resume(sys.argv[2])
Path(sys.argv[3]).write_text(json.dumps({"won": claim.status is ResumeStatus.claimed}))
while not Path(sys.argv[4]).exists():
    time.sleep(0.01)
"""


def test_two_resumes_cannot_both_take_one_request(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """#48/1: exactly one process owns the wait, the other is told `busy`.

    A plain `save()` let both read the same dead-owner receipt, both decide
    they may attach, and both open a session on one conversation — with the
    last writer's pid lying about who is really working.
    """
    store = ReceiptStore(Paths(home=tmp_path))
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=999_999,  # a dead owner
        )
    )
    script = tmp_path / "resumer.py"
    script.write_text(RESUMER)
    results = [tmp_path / f"r-{index}" for index in range(2)]
    stop = tmp_path / "stop"
    children = [
        child(
            [sys.executable, str(script), str(tmp_path), "pr-1", str(result), str(stop)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        for result in results
    ]
    deadline = time.monotonic() + 60
    while not all(result.exists() for result in results) and time.monotonic() < deadline:
        time.sleep(0.01)
    stop.write_text("", encoding="utf-8")  # both have reported: the winner may go
    for resumer in children:
        resumer.wait(timeout=60)

    won = [json.loads(result.read_text())["won"] for result in results if result.exists()]
    assert len(won) == 2, "both resumers must report"
    assert sum(won) == 1, "only one process may own the wait"


def test_a_live_owner_cannot_be_taken_by_a_resume(store: ReceiptStore) -> None:
    """The owner check is under the lock, not read and then trusted."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=os.getpid(),  # a live process, not us
            extra=owner_extra(),
        )
    )
    claim = store.claim_resume("pr-1")
    assert claim.status is ResumeStatus.busy, "a live owner keeps the request"


def test_a_resume_of_a_taken_request_reports_busy(store: ReceiptStore) -> None:
    """The use case turns a lost claim into `busy`, not into an attachment."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=os.getpid(),
            extra=owner_extra(),
        )
    )
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.busy
    assert channel.waited == [], "the loser must not open a session on the conversation"


def test_every_corrupt_receipt_shape_is_unreadable_and_never_frees_the_id(
    store: ReceiptStore,
) -> None:
    """#48/3: `_parse` is total; damage fails closed instead of raising."""
    assert store.claim("pr-1")
    path = store.path("pr-1")
    for body in (
        b'{"request_id":"pr-1","state":',  # truncated
        b'{"request_id":"pr-1","state":"accepted","submitted":"no","pid":"abc"}',
        b'{"request_id":"pr-1","state":"accepted","submitted":"no","pid":1,"outcome":"\xff"}',
        b"not json at all",
        b"[]",
    ):
        path.write_bytes(body)
        receipt, unreadable = store.load_unreadable("pr-1")
        assert receipt is None and unreadable, body
        assert not store.claim("pr-1"), f"a corrupt receipt must not free the id: {body!r}"


def test_a_negative_or_impossible_field_is_normalised_not_raised(store: ReceiptStore) -> None:
    """#48/3: an out-of-range value is 0, not an exception."""
    store.path("pr-1").parent.mkdir(parents=True, exist_ok=True)
    store.path("pr-1").write_text(
        '{"request_id":"pr-1","state":"accepted","submitted":"no","pid":-3,'
        '"created_at":-5,"updated_at":true}',
        encoding="utf-8",
    )
    receipt, unreadable = store.load_unreadable("pr-1")
    assert receipt is not None and not unreadable
    assert receipt.pid == 0
    assert receipt.created_at == 0
    assert receipt.updated_at == 0


def test_a_receipt_naming_another_request_is_never_trusted(store: ReceiptStore) -> None:
    """#48/2: the file a receipt lives in is the request it belongs to.

    `a.json` claiming to be `b` used to be accepted, and `save` then wrote
    `b.json` — so a resume could take `a`, attach to `b`'s conversation, and
    leave `a` untouched.
    """
    store.path("a").parent.mkdir(parents=True, exist_ok=True)
    store.path("a").write_text(
        '{"request_id":"b","state":"submitted","submitted":"yes",'
        '"conversation_id":"conversation-b","pid":999999}',
        encoding="utf-8",
    )

    receipt, unreadable = store.load_unreadable("a")
    assert receipt is None and unreadable, "a mismatched id is a damaged receipt"
    assert store.claim_resume("a").status is ResumeStatus.refused
    assert not store.path("b").exists(), "the other request's file must not be written"
    assert store.load("a") is None, "and `a` was not silently accepted either"


def test_a_resume_of_a_mismatched_receipt_attaches_to_nothing(store: ReceiptStore) -> None:
    """The use case must not open a session on the borrowed conversation."""
    store.path("a").parent.mkdir(parents=True, exist_ok=True)
    store.path("a").write_text(
        '{"request_id":"b","state":"submitted","submitted":"yes",'
        '"conversation_id":"conversation-b","pid":999999}',
        encoding="utf-8",
    )
    channel = FakeChannel()

    outcome = asyncio.run(lifecycle.resume("a", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]

    assert channel.waited == [], "no attachment to another request's conversation"
    assert outcome.status is not RequestStatus.completed


def test_a_receipt_without_an_id_is_its_file_name(store: ReceiptStore) -> None:
    """An older receipt may omit the field; the file name still decides."""
    store.path("pr-1").parent.mkdir(parents=True, exist_ok=True)
    store.path("pr-1").write_text(
        '{"state":"completed","submitted":"yes","outcome":"completed"}', encoding="utf-8"
    )
    receipt, unreadable = store.load_unreadable("pr-1")
    assert receipt is not None and not unreadable
    assert receipt.request_id == "pr-1"


@pytest.mark.parametrize(
    ("content", "label"),
    [
        (None, "missing file"),
        (b"not json at all", "invalid JSON"),
        (b'{"type": "nonsense"}', "invalid schema"),
        (b'{"$ref": "https://example.com/s.json"}', "remote $ref"),
        (b"\xff\xfe", "not UTF-8"),
    ],
)
def test_a_bad_schema_is_a_schema_error_not_a_traceback(
    tmp_path: Path, content: bytes | None, label: str
) -> None:
    """#48/3: `resume --output-schema` must report the contract's envelope.

    The loader used to raise out of the use case, so a caller got a traceback
    instead of a `schema_error` — and `ask` reported the same input cleanly,
    which is the inconsistency this removes.
    """
    from chatgpt_use.application.use_cases import LifecyclePorts, Ports, execute
    from chatgpt_use.composition import build_channel  # noqa: F401 - only for typing
    from chatgpt_use.infrastructure.upgrade import SystemUpgrade

    schema = tmp_path / "schema.json"
    if content is not None:
        schema.write_bytes(content)

    store = ReceiptStore(Paths(home=tmp_path))
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )

    def refuse(_options: object) -> object:
        pytest.fail("a bad schema must be reported before the browser is opened")

    outcome = asyncio.run(
        execute(
            ResumeRequest(request_id="pr-1", output_schema=schema),
            channel=refuse,  # ty: ignore[invalid-argument-type]
            ports=Ports(
                upgrade=SystemUpgrade(),
                lifecycle=LifecyclePorts(receipts=store, init=_unused_init),
            ),
        )
    )

    assert outcome.status is RequestStatus.schema_error, label
    assert outcome.exit_code == 8, label
    assert outcome.error is not None
    assert outcome.error.kind is ErrorKind.schema_error, label
    assert outcome.error.submitted is Submitted.no, label


def test_ask_and_resume_report_a_bad_schema_the_same_way(tmp_path: Path) -> None:
    """One loader, one envelope: the two commands cannot drift."""
    from chatgpt_use.application.use_cases import LifecyclePorts, Ports, execute
    from chatgpt_use.infrastructure.upgrade import SystemUpgrade

    schema = tmp_path / "schema.json"
    schema.write_text("not json", encoding="utf-8")
    store = ReceiptStore(Paths(home=tmp_path))

    asked = asyncio.run(
        execute(
            AskRequest(prompt="hi", output_schema=schema, json_output=True),
            channel=lambda _options, **_kw: pytest.fail("no browser"),  # ty: ignore[invalid-argument-type]
            ports=Ports(
                upgrade=SystemUpgrade(),
                lifecycle=LifecyclePorts(receipts=store, init=_unused_init),
            ),
        )
    )
    resumed = asyncio.run(
        execute(
            ResumeRequest(request_id="pr-1", output_schema=schema),
            channel=lambda _options, **_kw: pytest.fail("no browser"),  # ty: ignore[invalid-argument-type]
            ports=Ports(
                upgrade=SystemUpgrade(),
                lifecycle=LifecyclePorts(receipts=store, init=_unused_init),
            ),
        )
    )
    assert asked.status is resumed.status is RequestStatus.schema_error
    assert asked.error is not None and resumed.error is not None
    assert asked.error.kind is resumed.error.kind is ErrorKind.schema_error


# ---------------------------------------------------------------------------
# Review round seven: state transitions are serialized and lossless
# ---------------------------------------------------------------------------


class _Interleaved(ReceiptStore):
    """A store whose reader is overtaken by another writer, deterministically.

    It is the interleaving the review describes, not a timing race: the value
    read by one command is made stale by a second command before the first
    writes, and the test asserts the newer value survives.
    """

    def __init__(self, paths: Paths) -> None:
        super().__init__(paths)
        self.overtaken = False
        self.after_load: Callable[[], None] | None = None

    def load(self, request_id: str) -> Receipt | None:
        receipt = super().load(request_id)
        # The first read of a command is the one that can be overtaken.
        if self.after_load is not None and not self.overtaken:
            self.overtaken = True
            self.after_load()
        return receipt


def test_a_cancel_does_not_overwrite_a_state_recorded_meanwhile(tmp_path: Path) -> None:
    """The late writer must not roll back a newer transition.

    `cancel` reads the receipt, decides the request is finished, and another
    command records a newer outcome in between. Writing the receipt the cancel
    read would silently discard that outcome.
    """
    paths = Paths(home=tmp_path)
    store = _Interleaved(paths)
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=999_999,
        )
    )

    def record_completion() -> None:
        # Another run finishes the request while cancel is deciding.
        store._save(
            Receipt(
                request_id="pr-1",
                state=ReceiptState.completed,
                submitted=Submitted.yes,
                conversation_id="c-1",
                outcome="completed",
                pid=999_999,
            )
        )

    store.after_load = record_completion
    channel = FakeChannel()  # reports "nothing to stop"

    asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]

    final = store.load("pr-1")
    assert final is not None
    assert final.state is ReceiptState.completed, "the newer outcome survived"
    assert final.outcome == "completed"


def test_a_resume_that_finishes_does_not_leave_its_own_pid_as_the_owner(
    store: ReceiptStore,
) -> None:
    """After a failed wait the receipt is nobody's again.

    Leaving this process's pid behind makes `status` report `running` and
    makes `cancel` believe a live owner exists — so it signals this very
    process instead of stopping the conversation.
    """
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=999_999,
        )
    )

    class TimingOut(FakeChannel):
        async def await_reply(self, conversation_id: str, *, budget: float) -> str:
            raise AppError(ErrorKind.timeout, "the re-read timed out")

    asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=TimingOut()))  # ty: ignore[invalid-argument-type]
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.pid == 999_999, "the owner is the one it was, not this process"

    # And a cancel therefore stops the conversation rather than signalling us.
    channel = FakeChannel()
    asyncio.run(lifecycle.cancel("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert channel.stopped == ["c-1"]


def test_a_completed_receipt_is_never_reopened_by_a_claim(store: ReceiptStore) -> None:
    """Taking a settled request for a resume would un-finish it."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.completed,
            submitted=Submitted.yes,
            conversation_id="c-1",
            outcome="completed",
            pid=999_999,
        )
    )
    claim = store.claim_resume("pr-1")
    assert claim.status is ResumeStatus.finished
    assert claim.receipt is not None
    assert claim.receipt.state is ReceiptState.completed, "the request stays over"
    assert claim.receipt.outcome == "completed"
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.pid == 999_999, "a finished request keeps its owner"


# ---------------------------------------------------------------------------
# Review round seven: the extractor serves every JSON Schema type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected", "label"),
    [
        ('{"a": 1}', {"a": 1}, "object"),
        ("[1, 2, 3]", [1, 2, 3], "array"),
        ('"a string"', "a string", "string"),
        ("42", 42, "number"),
        ("true", True, "boolean"),
        ("null", None, "null"),
        ("Result: [1, 2, 3]", [1, 2, 3], "array in prose"),
        ("count: 42", 42, "number in prose"),
        ("verdict: true", True, "boolean in prose"),
        ('name: "x"', "x", "string in prose"),
        ("```json\n[1, 2]\n```", [1, 2], "fenced array"),
    ],
)
def test_the_extractor_handles_every_json_value_type(
    reply: str, expected: object, label: str
) -> None:
    """`Draft202012Validator` accepts any value, so extraction must too."""
    from chatgpt_use.domain.structured import extract_value

    assert extract_value(reply) == expected, label


def test_a_schema_for_a_non_object_reply_completes() -> None:
    """The whole `--output-schema` path, for an array schema."""
    from chatgpt_use.application.ask import envelope_for
    from chatgpt_use.domain.structured import load_schema

    schema = load_schema({"type": "array", "items": {"type": "integer"}, "minItems": 2})
    outcome = envelope_for("Result: [1, 2, 3]", schema)
    assert outcome.status is RequestStatus.completed
    assert outcome.result == {"value": [1, 2, 3]}


def test_a_number_inside_a_sentence_is_not_an_answer() -> None:
    """Extraction must not turn prose into a value nobody offered."""
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value("3 credits left")


def test_a_truncated_value_still_says_so() -> None:
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value('{"a": [1, 2')


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('answer: "42"', "42"),
        ('answer: "true"', "true"),
        ('answer: "null"', "null"),
        ('answer: "a \\"quote\\" inside"', 'a "quote" inside'),
        ('answer: "back\\\\slash"', "back\\slash"),
    ],
)
def test_a_quoted_scalar_stays_a_string(reply: str, expected: object) -> None:
    """A quoted value is a string, whatever it looks like (PR #48, finding 4).

    `"42"` is the string "42", not the number 42 — a schema that says
    `type: string` has to see the string, and one that says `type: number`
    has to refuse it.
    """
    from chatgpt_use.domain.structured import extract_value

    assert extract_value(reply) == expected


def test_a_string_wins_over_a_number_that_comes_first() -> None:
    """The quoted value is the answer, even when a number precedes it."""
    from chatgpt_use.domain.structured import extract_value

    assert extract_value('The count is 7. Result: "42"') == "42"


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('[1, 2, 3]\n{"value": 42}', [1, 2, 3]),
        ('{"value": 42}\n[1, 2, 3]', {"value": 42}),
        ('{"outer": {"inner": 1}}', {"outer": {"inner": 1}}),
    ],
)
def test_structures_are_scanned_in_source_order(reply: str, expected: object) -> None:
    """The first structure in the reply is the answer (PR #48, finding 5)."""
    from chatgpt_use.domain.structured import extract_value

    assert extract_value(reply) == expected


def test_a_damaged_structure_yields_no_fragment() -> None:
    """A value inside a broken structure is a fragment of it, not an answer."""
    from chatgpt_use.domain.structured import extract_value

    with pytest.raises(ValueError):
        extract_value('{"broken": {"value": 42}')


def test_a_malformed_ledger_line_never_raises() -> None:
    """Telemetry must not be able to stop a turn.

    `count_recent` runs inside `Throttle.note_event`, right before the browser
    is opened; a line that parses but is not an object used to raise
    `AttributeError` there.
    """
    from chatgpt_use.infrastructure.ledger import count_recent

    lines = [
        "[]",
        "null",
        "42",
        '"a string"',
        '{"v": 1}',
        '{"ts": "not a number"}',
        '{"ts": 100, "kind": "page_load"}',
        "a torn first line",
    ]
    assert count_recent(lines, "page_load", 200, 3600) == 1


def test_a_fractional_cooldown_timestamp_is_damage(tmp_path: Path) -> None:
    """Unix seconds are integers; `1234.9` is not a value anyone meant."""
    from chatgpt_use.infrastructure.throttle import Throttle

    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    throttle.path.write_text('{"until": 1234.9}', encoding="utf-8")
    state, unreadable = throttle.read()
    assert state is None and unreadable
    assert throttle.refuse_message() is not None, "and it still fails closed"


def test_an_illegal_transition_is_refused_by_the_store(store: ReceiptStore) -> None:
    """The lifecycle is the contract's, and the store is where it is enforced.

    A receipt that is over keeps the outcome it recorded: a late write does
    not reopen a finished request (PR #48 review, round eight).
    """
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.completed,
            submitted=Submitted.yes,
            conversation_id="c-1",
            outcome="completed",
        )
    )
    kept = store.finish(
        "pr-1",
        status="failed",
        submitted=Submitted.yes,
        error=ErrorInfo(kind=ErrorKind.error, message="late"),
        conversation_id=None,
    )
    assert kept is not None
    assert kept.state is ReceiptState.completed
    assert store.load("pr-1").state is ReceiptState.completed  # ty: ignore[missing-union-attribute]


def test_a_legal_transition_still_passes(store: ReceiptStore) -> None:
    """The guard must not block the transitions the lifecycle uses."""
    assert store.claim("pr-1")
    moved = store.finish(
        "pr-1",
        status="completed",
        submitted=Submitted.yes,
        error=None,
        conversation_id="c-1",
    )
    assert moved is not None
    assert moved.state is ReceiptState.completed
    assert moved.submitted is Submitted.yes


# ---------------------------------------------------------------------------
# Review round nine: the persistence failures the user has to hear about
# ---------------------------------------------------------------------------


def _broken_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every receipt write fails, the way a full disk does."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(receipts_module, "write_atomic", refuse)


def test_a_failed_receipt_write_is_raised_by_the_store(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A receipt that could not be written is not a receipt."""
    assert store.claim("pr-1")
    _broken_write(monkeypatch)
    with pytest.raises(ReceiptWriteError) as caught:
        store.finish("pr-1", status="completed", submitted=None, error=None, conversation_id="c-1")
    assert "could not save the receipt" in str(caught.value)


def test_a_failed_atomic_replace_leaves_the_old_receipt_alone(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename is the write: if it fails, the old receipt is still there."""
    assert store.claim("pr-1")
    before = store.load("pr-1")
    assert before is not None

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("the rename did not happen")

    monkeypatch.setattr("chatgpt_use.infrastructure.atomic.os.replace", refuse)
    with pytest.raises(ReceiptWriteError):
        store.finish("pr-1", status="completed", submitted=None, error=None, conversation_id="c-1")
    after = store.load("pr-1")
    assert after is not None
    assert after.state is ReceiptState.accepted, "the receipt that was there is untouched"
    assert not list(store.path("pr-1").parent.glob("*.tmp")), "the temp file is cleaned up"


def test_a_failed_lock_is_not_reported_as_busy(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock that cannot be taken is a persistence failure, not `busy`."""

    @contextmanager
    def refuse(_target: Path) -> Generator[None]:
        raise OSError("the lock file cannot be opened")
        yield

    monkeypatch.setattr(receipts_module, "file_lock", refuse)
    with pytest.raises(ReceiptWriteError):
        store.claim_resume("pr-1")


def test_an_unreadable_receipt_refuses_to_send(store: ReceiptStore) -> None:
    """A receipt nobody can read proves nothing, so the id is not free."""
    store.path("pr-1").parent.mkdir(parents=True, exist_ok=True)
    store.path("pr-1").write_text("{not json", encoding="utf-8")
    assert not store.claim("pr-1")


def test_the_answer_is_returned_when_the_receipt_cannot_be_saved(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ChatGPT answered; only the record of it is missing.

    The answer is still the answer — but the request's state is not durable,
    and the caller has to hear that: the outcome says so, whether or not the
    stderr that could have said it works.
    """
    said: list[str] = []
    _broken_write(monkeypatch)
    outcome = asyncio.run(
        run_ask(
            AskInput(prompt="hello", request_id="pr-1"),
            Ports(prompt=FakePrompt("the answer"), receipts=store, say=said.append),
        )
    )
    assert outcome.status is RequestStatus.failed, "the state of the request is not durable"
    assert outcome.result == {"text": "the answer"}
    assert outcome.error is not None
    assert "the request state could not be saved" in outcome.error.message
    assert said, "the caller has to hear that the state was not saved"
    assert "could not be saved" in said[0]


def test_a_request_that_cannot_be_claimed_is_never_sent(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim comes before the prompt: a failed claim means nothing went out."""

    def refuse(*_args: object, **_kwargs: object) -> bool:
        raise OSError("the receipt directory cannot be written")

    monkeypatch.setattr(receipts_module, "_create_new", refuse)
    prompt = FakePrompt("the answer")
    outcome = asyncio.run(
        run_ask(
            AskInput(prompt="hello", request_id="pr-1"),
            Ports(prompt=prompt, receipts=store),
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.no
    assert prompt.sent == [], "nothing may be sent when the request was not recorded"


def test_a_resume_that_cannot_save_its_receipt_still_returns_the_answer(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply arrived; the receipt that records it did not."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    said: list[str] = []
    real = receipts_module.write_atomic
    calls: list[object] = []

    def flaky(path: Path, text: str) -> None:
        # The claim works; the write that closes the request does not.
        calls.append(path)
        if len(calls) > 1:
            raise OSError("no space left on device")
        real(path, text)

    monkeypatch.setattr(receipts_module, "write_atomic", flaky)
    channel = FakeChannel(reply="the answer")
    outcome = asyncio.run(
        lifecycle.resume("pr-1", receipts=store, channel=channel, say=said.append)  # ty: ignore[invalid-argument-type]
    )
    assert outcome.status is RequestStatus.completed
    assert said, "the caller has to hear that the state was not saved"


def test_a_resume_that_cannot_claim_the_request_is_not_busy(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`busy` means somebody else holds the request; a broken store is not that."""
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
        )
    )
    _broken_write(monkeypatch)
    channel = FakeChannel(reply="the answer")
    outcome = asyncio.run(
        lifecycle.resume("pr-1", receipts=store, channel=channel)  # ty: ignore[invalid-argument-type]
    )
    assert outcome.status is RequestStatus.failed
    assert channel.waited == [], "nothing is waited for when the request cannot be claimed"


def test_a_ledger_that_cannot_be_written_only_warns(tmp_path: Path) -> None:
    """Telemetry never breaks the turn it describes."""
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    Ledger(blocked / "ledger.jsonl").record("page_load", {})
    assert Ledger(blocked / "ledger.jsonl").tail() == ""


def test_the_atomic_write_reports_a_failure_to_its_caller(tmp_path: Path) -> None:
    """The helper does not swallow: the caller decides what a failed write means."""
    with pytest.raises(OSError):
        write_atomic(tmp_path / "missing" / "state.json", "broken")


# ---------------------------------------------------------------------------
# Review round ten: the claim decides under the lock, and the disk tells the
# truth
# ---------------------------------------------------------------------------


def test_a_resume_that_loses_the_race_reports_the_finished_request(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan is made where the state is read, not before (PR #48, round ten).

    Another run finished the request between the first read and the claim:
    the resume must report it and open no browser, and the finished receipt
    must keep its owner and its stamp.
    """
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=999_999,  # a dead owner
        )
    )
    original_load = store.load
    stamped: list[int] = []
    finished = False

    def load_then_finish(request_id: str) -> Receipt | None:
        nonlocal finished
        current = original_load(request_id)
        if not finished:
            # The other run finishes the request between the first read and
            # the claim. The flag goes up first: the write reads the receipt
            # too, and it must not finish it a second time.
            finished = True
            store.finish(
                request_id,
                status="completed",
                submitted=Submitted.yes,
                error=None,
                conversation_id="c-1",
            )
            done = original_load(request_id)
            assert done is not None
            stamped.append(done.updated_at)
        return current

    monkeypatch.setattr(store, "load", load_then_finish)
    channel = FakeChannel()
    outcome = asyncio.run(lifecycle.resume("pr-1", receipts=store, channel=channel))  # ty: ignore[invalid-argument-type]
    assert outcome.status is RequestStatus.already_finished
    assert channel.waited == [], "a request that finished must not open a browser"
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.completed
    assert receipt.pid == 999_999, "the claim must not take a finished request"
    assert receipt.updated_at == stamped[0], "and must not restamp it either"


def test_a_rollback_never_resurrects_a_cancelled_request(store: ReceiptStore) -> None:
    """A request that was stopped on purpose keeps its outcome (PR #48, round ten).

    The wait failed and another run recorded the stop: the rollback puts the
    request back only when its claim still stands, never over an outcome
    somebody else recorded.
    """
    store._save(
        Receipt(
            request_id="pr-1",
            state=ReceiptState.submitted,
            submitted=Submitted.yes,
            conversation_id="c-1",
            pid=999_999,
        )
    )
    claim = store.claim_resume("pr-1")
    assert claim.status is ResumeStatus.claimed
    assert claim.claimed is not None and claim.receipt is not None
    store.record_stop("pr-1", status="cancelled")
    store.release_resume("pr-1", claimed=claim.claimed, previous=claim.receipt)
    receipt = store.load("pr-1")
    assert receipt is not None
    assert receipt.state is ReceiptState.failed
    assert receipt.outcome == "cancelled"


def test_a_claim_that_cannot_take_the_lock_is_a_persistence_failure(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock that cannot be opened is not a free id (PR #48, round ten)."""

    @contextmanager
    def refuse(_target: Path) -> Generator[None]:
        raise OSError("the lock file cannot be opened")
        yield

    store._save(Receipt(request_id="pr-1", state=ReceiptState.failed, submitted=Submitted.no))
    monkeypatch.setattr(receipts_module, "file_lock", refuse)
    with pytest.raises(ReceiptWriteError):
        store.claim("pr-1")


def test_a_directory_sync_that_fails_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused sync is a platform limit; a failed one is a broken disk.

    Only the first may pass unnoticed: a rename whose durability was not
    confirmed is not a durable write (PR #48, round ten).
    """
    import errno

    from chatgpt_use.infrastructure import atomic

    def failing(_handle: int) -> None:
        raise OSError(errno.EIO, "input/output error")

    monkeypatch.setattr(os, "fsync", failing)
    with pytest.raises(OSError):
        atomic.fsync_dir(tmp_path)

    def unsupported(_handle: int) -> None:
        raise OSError(errno.EINVAL, "invalid argument")

    monkeypatch.setattr(os, "fsync", unsupported)
    atomic.fsync_dir(tmp_path)  # a platform that cannot: not an error


def test_a_receipt_that_cannot_be_synced_is_not_a_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store says so when the disk refuses the rename (PR #48, round ten)."""
    from chatgpt_use.infrastructure import atomic

    def failing(_directory: Path) -> None:
        raise OSError("the directory could not be synced")

    monkeypatch.setattr(atomic, "fsync_dir", failing)
    with pytest.raises(OSError):
        write_atomic(tmp_path / "state.json", "{}")

    monkeypatch.setattr(receipts_module, "fsync_dir", failing)
    store = ReceiptStore(Paths(home=tmp_path))
    with pytest.raises(ReceiptWriteError):
        store.claim("pr-1")


def test_a_brace_in_prose_does_not_hide_the_json_below_it() -> None:
    """Prose braces open nothing (PR #48, round ten).

    A `{` that cannot begin a JSON value is prose, and the JSON below it is
    still the answer — while a damaged JSON structure still hides what is
    inside it.
    """
    from chatgpt_use.domain.structured import extract_value

    assert extract_value('Here is the result {some explanatory text\n{"ok": true}') == {"ok": True}
    with pytest.raises(ValueError):
        extract_value('{"a": {"b": 1}')
