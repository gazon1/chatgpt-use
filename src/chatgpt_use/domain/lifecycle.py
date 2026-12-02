"""The receipt-driven commands as pure rules: `status`, `resume`, `cancel`.

A request that `ask --request-id` sent is looked up, never re-asked. These are
the decisions that make that true, and they are pure — a receipt in, an
outcome out — because a live browser is exactly what must not be needed to
answer "what happened to my request?".

Transcribed from `src/cmd/status.rs`, `src/cmd/resume.rs` and
`src/cmd/cancel.rs`; `contract.json` → `envelopes.status|resume|cancel` fixes
the shape.
"""

from __future__ import annotations

from enum import StrEnum

from .errors import ErrorKind, RequestStatus, Submitted
from .models import (
    CommandOutcome,
    ErrorInfo,
    OwnerState,
    Receipt,
    ReceiptState,
    has_reply,
    owner_holds,
    recoverable,
    reported_state,
)

__all__ = [
    "CancelRoute",
    "busy",
    "cancel_route",
    "finished",
    "quoted",
    "recoverable",
    "resume_plan",
    "status_json",
    "waiting",
]


def quoted(value: str) -> str:
    r"""A string as Rust's `{:?}` writes it: `"id"`, not `'id'`.

    The contract's messages are fixed text and use Rust's spelling; a caller
    matching on them (or a snapshot test) must not see Python's repr.
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


class CancelRoute(StrEnum):
    """How a cancel reaches the request it names."""

    settled = "settled"
    marker = "marker"
    signal = "signal"
    attach = "attach"


def status_json(receipt: Receipt, owner: OwnerState) -> dict[str, object]:
    """`contract.json` → `envelopes.status`: the receipt's fields, resolved.

    A receipt still marked in-flight is resolved by whether its owner holds
    it. An owner that died before recording anything may still have pressed
    Enter, so `submitted` becomes `unknown` there — never `no`, which would
    free an id whose prompt may be in a conversation.
    """
    state = reported_state(receipt, owner_holds(owner))
    submitted = Submitted.unknown if state == "submission_unknown" else receipt.submitted
    return {
        "request_id": receipt.request_id,
        "state": state,
        "submitted": str(submitted),
        "conversation_id": receipt.conversation_id,
        "outcome": receipt.outcome,
        "error": None if receipt.error is None else receipt.error.message,
        "created_at": receipt.created_at,
        "updated_at": receipt.updated_at,
    }


def _refusal(
    status: RequestStatus,
    kind: ErrorKind,
    message: str,
    submitted: Submitted,
) -> CommandOutcome:
    return CommandOutcome(
        status=status,
        error=ErrorInfo(kind=kind, message=message, submitted=submitted),
    )


def resume_plan(receipt: Receipt, owner: OwnerState) -> str | CommandOutcome:
    """What a receipt allows: the conversation to attach to, or why not.

    Never "send it again". A request that is still running belongs to its
    owner; one that was never sent is left to `ask`; one that may have been
    sent but recorded no conversation cannot be attached to, and resending it
    could post the same prompt twice.

    A request that is over is reported, not waited for: a completed request
    has no reply left to wait for, so no browser is opened for it (PR #48
    review, finding 3).
    """
    request_id = receipt.request_id
    state = reported_state(receipt, owner_holds(owner))
    if state == "running":
        return _refusal(
            RequestStatus.busy,
            ErrorKind.busy,
            f'request "{request_id}" is still running (pid {receipt.pid}); not attaching to it',
            receipt.submitted,
        )
    if receipt.state is ReceiptState.completed:
        return finished(receipt)
    if receipt.state is ReceiptState.failed:
        if receipt.submitted is Submitted.no:
            return _refusal(
                RequestStatus.failed,
                ErrorKind.not_submitted,
                f'request "{request_id}" was never sent, so there is nothing to resume; '
                "send it again with ask",
                Submitted.no,
            )
        if not recoverable(receipt):
            return _refusal(
                RequestStatus.failed,
                ErrorKind.error,
                f'request "{request_id}" failed ({receipt.outcome or "unknown"}) and cannot '
                "be resumed; it will not be resent",
                receipt.submitted,
            )
    if receipt.conversation_id is not None:
        return receipt.conversation_id
    return _refusal(
        RequestStatus.submission_unknown,
        ErrorKind.no_conversation,
        f'request "{request_id}" has no recorded conversation (state {state}); there is '
        "nothing to attach to, and it will not be resent. Check the ChatGPT sidebar.",
        Submitted.yes if receipt.submitted is Submitted.yes else Submitted.unknown,
    )


def busy(receipt: Receipt) -> CommandOutcome:
    """Somebody else holds the request: `busy`, and nothing is attached to it.

    The receipt's own state may still look resumable — a request that failed
    while waiting for its answer, for instance — but a live owner is working on
    it, and a second wait on one conversation is exactly what must not happen.
    """
    return _refusal(
        RequestStatus.busy,
        ErrorKind.busy,
        f'request "{receipt.request_id}" is being resumed by another process; not attaching to it',
        receipt.submitted,
    )


def cancel_route(receipt: Receipt, owner: OwnerState) -> CancelRoute:
    """How a cancel reaches this request.

    A settled request is reported, not touched. A live `agent-mcp` owner holds
    other requests too, so a signal would end all of them and it is asked
    through its marker instead; a live CLI owner takes SIGTERM as its cancel;
    and a dead owner means the conversation is stopped from here.

    Only a process that is provably ours is signalled. An owner that could
    not be identified is not ours to signal, so the conversation is stopped
    from here instead — the pid existing is not a reason to send it a signal
    (PR #48 review, round eleven).
    """
    settled = receipt.state in (ReceiptState.completed, ReceiptState.failed)
    if settled or (not owner_holds(owner) and has_reply(receipt)):
        return CancelRoute.settled
    if owner is not OwnerState.alive:
        return CancelRoute.attach
    if receipt.extra.get("owner") == "mcp":
        return CancelRoute.marker
    return CancelRoute.signal


def finished(receipt: Receipt) -> CommandOutcome:
    """A request that already ended, in cancel's terms.

    Only a recorded `cancelled` is a confirmed cancel; a reply that exists
    means the request finished before the stop could land, and anything else
    is an outcome nobody confirmed.
    """
    status = {
        "cancelled": RequestStatus.cancelled,
        "cancel_requested": RequestStatus.cancel_requested,
        "completed": RequestStatus.already_finished,
        "schema_violation": RequestStatus.already_finished,
        "unparseable": RequestStatus.already_finished,
    }.get(receipt.outcome or "", RequestStatus.unknown)
    return CommandOutcome(
        status=status,
        extra={"outcome": receipt.outcome, "submitted": str(receipt.submitted)},
    )


def waiting(what: str) -> CommandOutcome:
    """Stop was asked for, and the owner has not recorded how it ended.

    `cancel_requested` is the honest answer: the reply may still be
    generating, and reporting `cancelled` would claim something nobody saw.
    `contract.json` → `envelopes.cancel.cancel_requested` fixes the rest.
    """
    return CommandOutcome(
        status=RequestStatus.cancel_requested,
        extra={
            "outcome": "cancel_requested",
            "message": f"{what}; it has not recorded an outcome yet",
        },
    )
