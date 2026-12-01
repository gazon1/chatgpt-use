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
    "CommandOutcome",
    "ErrorInfo",
    "Receipt",
    "ReceiptState",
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
    """What a command returns: a status, an optional result, an optional error."""

    status: RequestStatus
    result: Mapping[str, Any] | None = None
    error: ErrorInfo | None = None
    conversation_id: str | None = None
    request_id: str | None = None
    text: str | None = None

    @property
    def exit_code(self) -> int:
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
