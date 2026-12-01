"""The protocol-neutral models of the frozen contract.

Everything here is a plain dataclass or an enum: the domain state is not a
Pydantic model, and it does not know about Typer, Litestar, the MCP SDK or the
browser adapters.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from .errors import EXIT_CODES, ErrorKind, RequestStatus, Submitted

__all__ = [
    "RECEIPT_TRANSITIONS",
    "CommandOutcome",
    "ErrorInfo",
    "Receipt",
    "ReceiptState",
    "can_transition",
    "has_reply",
    "may_send",
    "merge_submitted",
    "reported_state",
    "valid_request_id",
]


def valid_request_id(request_id: str) -> bool:
    """`contract.json` → `receipts.id_rules`: letters, digits, `.`, `_` and `-`,
    at most 128 characters, and it must not start with a dot.

    The id becomes a file name, so this is also what keeps a receipt inside
    the requests directory.
    """
    return (
        0 < len(request_id) <= 128
        and not request_id.startswith(".")
        and all(char.isascii() and (char.isalnum() or char in "._-") for char in request_id)
    )


@dataclass(frozen=True, slots=True)
class ErrorInfo:
    """The `error` object of an envelope."""

    kind: ErrorKind
    message: str
    submitted: Submitted | None = None

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"kind": str(self.kind), "message": self.message}
        if self.submitted is not None:
            payload["submitted"] = str(self.submitted)
        return payload


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    """What a command returns: a status, an optional result, an optional error.

    `extra` is for the envelopes that carry a field of their own next to
    `status` (`raw` and `errors` of a schema violation, `outcome` and
    `submitted` of a cancel). It never overwrites a typed field.

    `text` is what a text-mode command prints instead of the envelope, and
    `stderr` is a diagnostic that belongs on stderr — `status` reports a
    missing receipt that way, with an exit code, rather than pretending to be
    a status envelope.
    """

    status: RequestStatus
    result: Mapping[str, Any] | None = None
    error: ErrorInfo | None = None
    conversation_id: str | None = None
    request_id: str | None = None
    text: str | None = None
    stderr: str | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)
    exit_override: int | None = None

    @property
    def exit_code(self) -> int:
        if self.exit_override is not None:
            return self.exit_override
        return EXIT_CODES[self.status]

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"status": str(self.status)}
        if self.result is not None:
            payload["result"] = dict(self.result)
        if self.error is not None:
            payload["error"] = self.error.to_json()
        if self.conversation_id is not None:
            payload["conversation_id"] = self.conversation_id
        if self.request_id is not None:
            payload["request_id"] = self.request_id
        if self.text is not None:
            payload["text"] = self.text
        for key, value in self.extra.items():
            payload.setdefault(key, value)
        return payload


class ReceiptState(StrEnum):
    """`contract.json` → `receipts.states`: the state stored in the receipt file."""

    accepted = "accepted"
    submitted = "submitted"
    completed = "completed"
    failed = "failed"


@dataclass(frozen=True, slots=True)
class Receipt:
    """The durable record of one request (`~/.chatgpt-use/requests/<id>.json`)."""

    request_id: str
    state: ReceiptState
    submitted: Submitted = Submitted.no
    outcome: str | None = None
    conversation_id: str | None = None
    pid: int = 0
    error: ErrorInfo | None = None
    created_at: int = 0
    updated_at: int = 0
    extra: Mapping[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        # The typed fields are the receipt; `extra` only adds what they do not
        # cover, it never overwrites them.
        payload: dict[str, Any] = {
            **self.extra,
            "request_id": self.request_id,
            "state": str(self.state),
            "submitted": str(self.submitted),
            "outcome": self.outcome,
            "conversation_id": self.conversation_id,
            "pid": self.pid,
            "error": self.error.to_json() if self.error else None,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        return payload


#: The frozen lifecycle of a receipt (`src/receipt.rs` in the Rust
#: reference): `accepted → submitted → completed | failed`. The two end states
#: are terminal — a receipt that is over is never rewritten.
RECEIPT_TRANSITIONS: Mapping[ReceiptState, frozenset[ReceiptState]] = {
    ReceiptState.accepted: frozenset({ReceiptState.submitted, ReceiptState.failed}),
    ReceiptState.submitted: frozenset({ReceiptState.completed, ReceiptState.failed}),
    ReceiptState.completed: frozenset(),
    ReceiptState.failed: frozenset(),
}


def can_transition(current: ReceiptState, target: ReceiptState) -> bool:
    """May a receipt move from `current` to `target`?

    The lifecycle is part of the frozen contract: a receipt that is over
    (`completed`, `failed`) never moves again, and a receipt that has not been
    submitted may still fail.
    """
    return target in RECEIPT_TRANSITIONS[current]


def may_send(receipt: Receipt | None) -> bool:
    """`contract.json` → `receipts.may_send_rule`: only a receipt with state
    `failed` and submitted `no` frees its id; everything else is a duplicate
    and must not be sent again.

    No receipt at all means the id was never used, so it is free.
    """
    if receipt is None:
        return True
    return receipt.state is ReceiptState.failed and receipt.submitted is Submitted.no


def merge_submitted(current: Submitted, observed: Submitted) -> Submitted:
    """The submission of a receipt is never downgraded.

    Once the prompt is known to have reached ChatGPT (`yes`), a later
    observation cannot make it look like it was never sent: the receipt would
    then free an id whose prompt is already in the conversation.
    """
    if current is Submitted.yes and observed is not Submitted.yes:
        return current
    return observed


def has_reply(receipt: Receipt) -> bool:
    """Does the receipt record a reply?

    A receipt that recorded one completed, whatever its `state` says now.
    """
    return receipt.outcome in ("completed", "schema_violation", "unparseable")


def reported_state(receipt: Receipt, owner_alive: bool) -> str:
    """`contract.json` → `receipts.states`: the state `status` reports.

    A receipt that is still marked in-flight is resolved by whether its owner
    is alive. A dead owner that never recorded a submission may still have
    pressed Enter, which is `submission_unknown` — not permission to resend.
    """
    if receipt.state in (ReceiptState.accepted, ReceiptState.submitted):
        if owner_alive:
            return "running"
        if has_reply(receipt):
            return "completed"
        return "submission_unknown" if receipt.state is ReceiptState.accepted else "detached"
    return str(receipt.state)
