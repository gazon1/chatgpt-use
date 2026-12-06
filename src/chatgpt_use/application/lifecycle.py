"""`status`, `resume` and `cancel`: the use cases around one receipt.

The point of these three is what they do NOT touch:

- **`status` never opens the browser.** It answers while another run holds the
  window, which is exactly when a caller asks (acceptance: "status works after
  owner exit without touching browser").
- **`resume` never sends.** It attaches to the conversation the receipt names
  and waits for the reply the server already holds.
- **`cancel` stops one request.** A live owner is signalled, or marked through
  its token file when it is an `agent-mcp` server that holds other requests
  too; a dead owner is attached to. Nothing else is stopped.

The decisions are the domain's (`domain.lifecycle`); this module is the
wiring, and the only place that knows a receipt is a file and a cancel is a
signal.
"""

from __future__ import annotations

import json
import os
import signal
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Protocol

from ..domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from ..domain.lifecycle import (
    CancelRoute,
    cancel_route,
    finished,
    quoted,
    status_json,
    waiting,
)
from ..domain.models import (
    CommandOutcome,
    ErrorInfo,
    OwnerState,
    Receipt,
    ReceiptState,
    ReceiptWriteError,
    ResumeClaim,
    ResumeStatus,
    valid_request_id,
)
from ..domain.structured import Schema
from .ask import envelope_for
from .channel import Channel

__all__ = [
    "CANCEL_POLL_SECS",
    "CANCEL_WAIT_SECS",
    "Receipts",
    "cancel",
    "resume",
    "status",
]

#: How long a cancel waits for the owner to record how it ended.
CANCEL_WAIT_SECS = 45.0

#: How often the receipt is read while a cancel waits.
CANCEL_POLL_SECS = 0.5


def _silent(_line: str) -> None:
    """The default diagnostic channel: nothing to say to."""


def _persistence_warning(say: Callable[[str], None], exc: ReceiptWriteError) -> None:
    """Say that the state of a request is not durable.

    A receipt that could not be written is not a receipt: the request's state
    is unknown, and the caller has to hear that rather than read a clean
    envelope (PR #48 review, issue 3).
    """
    say(f"warning: the request state could not be saved: {exc}")


class Receipts(Protocol):
    """The receipt store, as these use cases need it.

    The store owns the receipt lifecycle: these use cases say what happened,
    and the store decides what the receipt becomes. Nothing here builds a
    receipt by hand (PR #48 review, issue 1).
    """

    def load(self, request_id: str) -> Receipt | None: ...

    def owner(self, receipt: Receipt) -> OwnerState:
        """What is known about the process that owns `receipt`."""
        ...

    def cancel_marker(self, request_id: str, token: str) -> os.PathLike[str]: ...

    def claim_resume(self, request_id: str) -> ResumeClaim:
        """Take ownership of a request, atomically, and say what it decided."""
        ...

    def release_resume(
        self, request_id: str, *, claimed: Receipt, previous: Receipt
    ) -> Receipt | None:
        """Give the request back: this process stops being its owner."""
        ...

    def finish(
        self,
        request_id: str,
        *,
        status: str,
        submitted: Submitted | None,
        error: ErrorInfo | None,
        conversation_id: str | None,
    ) -> Receipt | None:
        """Close the request with its outcome, in one locked operation."""
        ...

    def record_stop(
        self, request_id: str, *, status: str, conversation_id: str | None
    ) -> Receipt | None:
        """Record what a stop achieved, in one locked operation."""
        ...


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def status(request_id: str, *, receipts: Receipts) -> CommandOutcome:
    """What happened to a request, from its receipt alone.

    `contract.json` → `envelopes.notes`: `status` prints the receipt's fields,
    not an envelope, and a failure goes to stderr with exit 1.
    """
    if not valid_request_id(request_id):
        return _refused(f'invalid request id "{request_id}"')
    receipt = receipts.load(request_id)
    if receipt is None:
        return _refused(f'no receipt for request "{request_id}"')
    fields = status_json(receipt, receipts.owner(receipt))
    return CommandOutcome(
        status=RequestStatus.completed,
        text=json.dumps(fields, ensure_ascii=False),
        extra=fields,
    )


def _refused(message: str) -> CommandOutcome:
    return CommandOutcome(status=RequestStatus.failed, stderr=f"error: {message}", exit_override=1)


# ---------------------------------------------------------------------------
# resume
# ---------------------------------------------------------------------------


async def resume(
    request_id: str,
    *,
    receipts: Receipts,
    channel: Channel,
    schema: Schema | None = None,
    say: Callable[[str], None] = _silent,
) -> CommandOutcome:
    """Wait for a lost request's reply on the server. Never sends anything.

    The receipt is claimed as `submitted` and owned by this process while the
    wait lasts, so `status` and `cancel` treat the wait as live and reach THIS
    process. The claim decides under the receipt's lock, so a request that
    ended between the first read and the claim is reported instead of waited
    for, and the conversation to attach to is the one the claim read. The
    claim is a lease: it is given back when the wait ends, however it ends.
    """
    if not valid_request_id(request_id):
        return _failure(ErrorKind.error, f'invalid request id "{request_id}"', Submitted.no)
    receipt = receipts.load(request_id)
    if receipt is None:
        return _failure(ErrorKind.error, f'no receipt for request "{request_id}"', Submitted.no)
    try:
        claim = receipts.claim_resume(request_id)
    except ReceiptWriteError as exc:
        # The request could not be taken, so nothing was waited for: this is a
        # persistence failure, not `busy` (PR #48 review, issue 3).
        return _tagged(
            _failure(
                ErrorKind.error, f"the request could not be claimed: {exc}", receipt.submitted
            ),
            request_id,
        )
    if claim.status is not ResumeStatus.claimed:
        # The claim decided, under the lock, that this request is not waited
        # for: it is over, somebody else holds it, or it cannot be resumed.
        refused = claim.outcome or _failure(
            ErrorKind.error, f'no receipt for request "{request_id}"', Submitted.no
        )
        return _tagged(refused, request_id)
    conversation = claim.conversation_id or ""
    prior = claim.receipt or receipt
    with _lease(receipts, request_id, claim, say=say):
        try:
            reply = await channel.await_reply(conversation, budget=channel.timeout)
            outcome = envelope_for(reply, schema)
        except AppError as exc:
            outcome = _failure(exc.kind, exc.message, exc.submitted or Submitted.yes)
        else:
            # Resume never sends, so a failure here says nothing about submission;
            # what the caller needs is whether the ORIGINAL request reached ChatGPT.
            outcome = _with_prior_submission(outcome, prior)
        if _replied(outcome):
            # One write closes the request: the store reads it, decides that the
            # reply proves the submission and saves the end state.
            try:
                receipts.finish(
                    request_id,
                    status=str(outcome.status),
                    submitted=None,
                    error=outcome.error,
                    conversation_id=conversation,
                )
            except ReceiptWriteError as exc:
                # The reply arrived; the record of it did not. The answer is still
                # returned, and the state is reported as unreliable (PR #48 review,
                # issue 3).
                _persistence_warning(say, exc)
    # A timeout, a throttle or a lost transport during the re-read says
    # nothing about the generation: it may still be running server-side, so
    # the receipt is left exactly as it is (PR #48 review, round two). That is
    # also why there is nothing to write here. Writing from `prior` would put
    # a stale value over whatever another run recorded meanwhile (round seven).
    text = None if outcome.result is None else outcome.result.get("text")
    return _tagged(
        _with_conversation(outcome, conversation, text=text if isinstance(text, str) else None),
        request_id,
    )


@contextmanager
def _lease(
    receipts: Receipts,
    request_id: str,
    claim: ResumeClaim,
    *,
    say: Callable[[str], None] = _silent,
) -> Generator[None]:
    """The claim a resume holds, given back when the wait ends — however it ends.

    The claim is a resource, not a step: a cancelled task, an exception
    nobody planned for, or a plain failure all have to give it back. A
    receipt left owned by a process that is no longer waiting for it makes
    the next `resume` report `busy` forever (PR #48 review, round eleven,
    finding 5).

    The rollback matches the claim it undoes: a request that ended
    meanwhile keeps the outcome it recorded, and a receipt that another run
    owns now is not touched.
    """
    try:
        yield
    finally:
        claimed = claim.claimed
        previous = claim.receipt
        if claimed is not None and previous is not None:
            try:
                receipts.release_resume(request_id, claimed=claimed, previous=previous)
            except ReceiptWriteError as exc:
                # The rollback failed. Whatever went wrong first still wins:
                # the original exception is not replaced by this one.
                _persistence_warning(say, exc)


def _replied(outcome: CommandOutcome) -> bool:
    return outcome.status in (
        RequestStatus.completed,
        RequestStatus.schema_violation,
        RequestStatus.unparseable,
    )


def _with_prior_submission(outcome: CommandOutcome, prior: Receipt) -> CommandOutcome:
    """A resume failure reports the ORIGINAL request's submission, not its own."""
    if outcome.error is None:
        return outcome
    return CommandOutcome(
        status=outcome.status,
        result=outcome.result,
        error=ErrorInfo(
            kind=outcome.error.kind,
            message=outcome.error.message,
            submitted=prior.submitted,
        ),
        conversation_id=outcome.conversation_id,
        extra=outcome.extra,
    )


# ---------------------------------------------------------------------------
# cancel
# ---------------------------------------------------------------------------


async def cancel(
    request_id: str,
    *,
    receipts: Receipts,
    channel: Channel,
    say: Callable[[str], None] = _silent,
) -> CommandOutcome:
    """Stop one request's generation, and say whether that is confirmed.

    With its owner alive the owner does the stopping: it is signalled, presses
    stop in its own tab — which only ever shows its own pinned conversation —
    and records the outcome. With the owner gone this attaches to the recorded
    conversation and stops that one. Either way `cancelled` is reported only
    when the record confirms it, and a stop that never confirms is
    `cancel_requested`, not a claim.

    Only a process that is provably ours is signalled: a pid that exists is
    not enough, because the pid may belong to a stranger that inherited it.
    """
    if not valid_request_id(request_id):
        return _tagged(
            _failure(ErrorKind.error, f'invalid request id "{request_id}"', None), request_id
        )
    receipt = receipts.load(request_id)
    if receipt is None:
        return _tagged(
            _failure(ErrorKind.error, f'no receipt for request "{request_id}"', None), request_id
        )

    route = cancel_route(receipt, receipts.owner(receipt))
    if route is CancelRoute.settled:
        return _tagged(finished(receipt), request_id)
    if route is CancelRoute.marker:
        return _tagged(_mark_owner(receipts, request_id, receipt), request_id)
    if route is CancelRoute.signal:
        return _tagged(_signal_owner(receipts, request_id, receipt.pid), request_id)
    outcome = await _stop_conversation(channel, receipt)
    _record_stop(receipts, receipt, outcome, say=say)
    return _tagged(outcome, request_id)


def _record_stop(
    receipts: Receipts,
    receipt: Receipt,
    outcome: CommandOutcome,
    *,
    say: Callable[[str], None] = _silent,
) -> None:
    """Persist what a stop achieved, so CLI and receipt cannot disagree.

    A confirmed stop is the request's outcome; a stop nobody confirmed is
    `cancel_requested`, which is also what a later `cancel` and `status` must
    report. A conversation with nothing left to stop is the completed request
    it already was — and a request that was already over is never rewritten
    (PR #48 review, finding 7).

    The store decides what the receipt becomes; this only says what happened.
    A receipt that cannot be written does not undo the stop — the stop
    happened — but the state of the request is then unknown, and the caller
    has to hear that (PR #48 review, issue 3).
    """
    if outcome.status not in (
        RequestStatus.cancelled,
        RequestStatus.cancel_requested,
        RequestStatus.already_finished,
    ):
        return
    try:
        receipts.record_stop(
            receipt.request_id,
            status=str(outcome.status),
            conversation_id=outcome.conversation_id,
        )
    except ReceiptWriteError as exc:
        _persistence_warning(say, exc)


def _mark_owner(receipts: Receipts, request_id: str, receipt: Receipt) -> CommandOutcome:
    """Ask a live `agent-mcp` owner to cancel, through the marker it watches."""
    token = receipt.extra.get("owner_token")
    if not isinstance(token, str) or not token:
        return _unknown(
            f"request {quoted(request_id)} is held by an agent-mcp server that recorded no owner "
            "token; cannot address it"
        )
    marker = receipts.cancel_marker(request_id, token)
    try:
        __import__("pathlib").Path(marker).write_text("", encoding="utf-8")
    except OSError as exc:
        return _unknown(f"could not write {marker}: {exc}")
    return _wait_settled(receipts, request_id, "asked the agent-mcp server holding it to cancel")


def _signal_owner(receipts: Receipts, request_id: str, pid: int) -> CommandOutcome:
    """Signal the live owner and wait for it to record how the cancel ended."""
    if pid == os.getpid():
        # Signalling ourselves would take this process down with the request
        # it is trying to stop — and it is not the owner of that request in
        # any useful sense: the receipt's pid is this command's own, left by a
        # `resume` that has already returned. Stop the conversation here.
        return CommandOutcome(
            status=RequestStatus.unknown,
            error=ErrorInfo(
                kind=ErrorKind.error,
                message=(
                    f"request {quoted(request_id)} is recorded as owned by this process "
                    "(pid %d), so there is nobody else to signal; stop it with a "
                    "`cancel` from another shell once the run is gone" % pid
                ),
            ),
        )
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        return _unknown(f"could not signal owner pid {pid}: {exc}")
    return _wait_settled(receipts, request_id, f"signalled owner pid {pid}")


def _wait_settled(receipts: Receipts, request_id: str, what: str) -> CommandOutcome:
    give_up = time.monotonic() + CANCEL_WAIT_SECS
    while time.monotonic() < give_up:
        receipt = receipts.load(request_id)
        if receipt is not None and receipt.state in (ReceiptState.completed, ReceiptState.failed):
            return finished(receipt)
        time.sleep(CANCEL_POLL_SECS)
    return waiting(what)


async def _stop_conversation(channel: Channel, receipt: Receipt) -> CommandOutcome:
    """Stop the reply of a request whose owner is gone."""
    conversation_id = receipt.conversation_id
    if conversation_id is None:
        return CommandOutcome(
            status=RequestStatus.unknown,
            error=ErrorInfo(
                kind=ErrorKind.no_conversation,
                message=(
                    f"request {quoted(receipt.request_id)} has no recorded conversation and "
                    "its owner is gone; there is nothing to stop. Check the ChatGPT sidebar."
                ),
                submitted=(
                    Submitted.yes if receipt.submitted is Submitted.yes else Submitted.unknown
                ),
            ),
        )
    try:
        outcome = await channel.cancel_pinned(conversation_id, budget=channel.timeout)
    except AppError as exc:
        if exc.kind is ErrorKind.cancelled:
            outcome = CommandOutcome(
                status=RequestStatus.cancelled,
                error=ErrorInfo(kind=exc.kind, message=exc.message, submitted=Submitted.yes),
            )
        else:
            # Cancel never sends: a failure here says nothing about submission.
            outcome = CommandOutcome(
                status=exc.status,
                error=ErrorInfo(kind=exc.kind, message=exc.message, submitted=receipt.submitted),
            )
    return _with_conversation(outcome, conversation_id)


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def _unknown(message: str) -> CommandOutcome:
    return CommandOutcome(
        status=RequestStatus.unknown, error=ErrorInfo(kind=ErrorKind.error, message=message)
    )


def _failure(kind: ErrorKind, message: str, submitted: Submitted | None) -> CommandOutcome:
    """The envelope of a typed failure: the kind decides the status.

    `AppError` owns that mapping (`contract.json` → `errors.kinds`); a receipt
    command that hardcoded `failed` would report a rate limit as a plain
    failure and give the caller the wrong exit code.
    """
    error = AppError(kind, message, submitted=submitted)
    return CommandOutcome(
        status=error.status,
        error=ErrorInfo(kind=kind, message=message, submitted=submitted),
    )


def _tagged(outcome: CommandOutcome, request_id: str) -> CommandOutcome:
    """`contract.json` → `envelopes.notes`: resume and cancel always carry the id."""
    return _rebuild(outcome, request_id=request_id)


def _with_conversation(
    outcome: CommandOutcome, conversation_id: str, *, text: str | None = None
) -> CommandOutcome:
    return _rebuild(
        outcome,
        conversation_id=conversation_id,
        text=outcome.text if text is None else text,
    )


def _rebuild(
    outcome: CommandOutcome,
    *,
    request_id: str | None = None,
    conversation_id: str | None = None,
    text: str | None = None,
) -> CommandOutcome:
    return CommandOutcome(
        status=outcome.status,
        result=outcome.result,
        error=outcome.error,
        conversation_id=outcome.conversation_id if conversation_id is None else conversation_id,
        request_id=outcome.request_id if request_id is None else request_id,
        text=outcome.text if text is None else text,
        stderr=outcome.stderr,
        extra=outcome.extra,
        exit_override=outcome.exit_override,
    )
