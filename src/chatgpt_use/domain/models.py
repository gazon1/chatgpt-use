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
    "TERMINAL_OUTCOMES",
    "CommandOutcome",
    "ConversationBusyError",
    "ConversationStoreError",
    "ErrorInfo",
    "OwnerState",
    "Receipt",
    "ReceiptState",
    "ReceiptWriteError",
    "ResumeClaim",
    "ResumeStatus",
    "can_close",
    "can_transition",
    "has_reply",
    "may_send",
    "merge_submitted",
    "owner_holds",
    "recoverable",
    "reported_state",
    "valid_conversation_name",
    "valid_request_id",
    "validate_conversation_id",
    "validate_conversation_name",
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


_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def valid_conversation_name(name: str) -> bool:
    """The safe file-name alphabet for a named conversation mapping."""
    return valid_request_id(name) and name.upper() not in _WINDOWS_RESERVED


def validate_conversation_name(name: str) -> None:
    if not valid_request_id(name):
        raise ValueError(
            f"invalid conversation name {name!r}: use letters, digits, '.', '_' or '-' (up to 128)"
        )
    if name.upper() in _WINDOWS_RESERVED:
        raise ValueError(f"invalid conversation name {name!r}: reserved file name on Windows")


def validate_conversation_id(conversation_id: object) -> str:
    """Validate a persisted ChatGPT conversation id before using it in a URL.

    The id comes from local state (and the browser) and is interpolated into a
    `/c/<id>` path. It must be a conservative single path segment.

    The parameter is `object`, not `str`, because the value comes from a JSON
    file: the `isinstance` check below IS the validation, and typing it `str`
    only told the caller — and the type checker — something that is not true
    until this function has run.
    """
    if not isinstance(conversation_id, str):
        raise ConversationStoreError("conversation id must be a non-empty string")
    cleaned = conversation_id.strip()
    if not cleaned or len(cleaned) > 128:
        raise ConversationStoreError("conversation id must be a non-empty string")
    if any(ch in cleaned for ch in "/?#\\") or any(
        ord(ch) < 32 or ord(ch) == 127 for ch in cleaned
    ):
        raise ConversationStoreError("conversation id contains unsafe URL characters")
    # ChatGPT ids are UUID-like today, but accept the conservative path-segment
    # alphabet to avoid coupling persistence to one opaque format.
    if not all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in cleaned):
        raise ConversationStoreError("conversation id contains unsafe characters")
    return cleaned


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


class ReceiptWriteError(RuntimeError):
    """A required receipt write failed.

    The receipt is the only durable record of what a request did, so a write
    that fails is not a warning nobody sees: whoever asked for the write has to
    say that the state of the request is unknown. It lives in the domain
    because both sides of the write need it — the store raises it, the use
    cases catch it (PR #48 review, issue 3).
    """


class ConversationStoreError(RuntimeError):
    """A named-conversation mapping could not be read or written safely."""


class ConversationBusyError(TimeoutError):
    """A named-conversation lock could not be acquired in time."""


class ProjectStateError(RuntimeError):
    """The pending state of a project creation could not be read or written.

    The note that says "a creation of this name may have happened" is what
    keeps a second project with the same name from being created. A state
    that cannot be read is not a state that says nothing happened: it is a
    state this tool cannot trust, and whoever asked for the project has to
    be told that.
    """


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


class OwnerState(StrEnum):
    """What is known about the process a receipt names.

    "Does the pid exist?" and "may this pid be signalled?" are two
    questions, and one answer for both is how a cancel ends up signalling a
    stranger: the pid is there, so the process "lives", but it may be
    somebody else's — the pid of a finished owner, reused.

    - `alive`: our own process is running and holds the request;
    - `finished`: it is gone, a zombie, or the pid belongs to another
      program — the owner does not hold the request any more;
    - `unknown`: something runs under that pid and it could not be
      identified, so it is neither ours to signal nor proven gone.
    """

    alive = "alive"
    finished = "finished"
    unknown = "unknown"


def owner_holds(owner: OwnerState) -> bool:
    """Does the owner still hold the request?

    An unknown owner does: nobody may take a request that somebody else may
    still be working on, so `unknown` is treated like `alive` everywhere
    except where a signal is sent (PR #48 review, round eleven).
    """
    return owner is not OwnerState.finished


class ResumeStatus(StrEnum):
    """What a resume claim decided.

    A claim has more than one answer: the request may be taken, held by
    somebody else, already over, or not resumable at all. They are different
    answers, and collapsing them into "no receipt" is what made a resume act
    on a state it had read before the claim (PR #48 review, round three).
    """

    claimed = "claimed"
    busy = "busy"
    finished = "finished"
    refused = "refused"


@dataclass(frozen=True, slots=True)
class ResumeClaim:
    """The decision a resume claim made, under the receipt's lock.

    The decision travels back with the receipt it was made on: the caller
    never acts on a state it read before the claim, and the conversation to
    attach to is the one the claimed receipt names.
    """

    status: ResumeStatus
    #: The receipt as it was read under the lock.
    receipt: Receipt | None = None
    #: The receipt as it was claimed — what a rollback has to match.
    claimed: Receipt | None = None
    #: The conversation the claim may attach to.
    conversation_id: str | None = None
    #: The refusal to report, when the claim did not take the request.
    outcome: CommandOutcome | None = None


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


def can_close(
    receipt: Receipt,
    target: ReceiptState,
    *,
    submitted: Submitted | None = None,
) -> bool:
    """May this receipt be closed in one write, to `target`?

    The step table stays what it is — `accepted → submitted → completed |
    failed`, the end states terminal — and a close is one write over it. Two
    exceptions, and both are the same exception: a reply that exists proves
    the prompt was submitted.

    - `accepted → completed` is the path `accepted → submitted → completed`
      closed in a single write, with the intermediate confirmation kept in
      the receipt as `submitted=yes` (PR #48 review, finding 1);
    - a `failed` receipt may only be closed by a recovery — the failure was a
      wait for an answer that has now arrived (`recoverable`).

    `submitted` is the submission the close will record, when the caller
    knows it: the reply itself is the proof.
    """
    current = receipt.state
    final = receipt.submitted if submitted is None else submitted
    if can_transition(current, target):
        return True
    if current is ReceiptState.accepted and target is ReceiptState.completed:
        return final is Submitted.yes
    if current is ReceiptState.failed and target is ReceiptState.completed:
        return recoverable(receipt)
    return False


#: The end a later reply may not rewrite: the request was stopped on purpose.
TERMINAL_OUTCOMES = frozenset({"cancelled"})


def recoverable(receipt: Receipt) -> bool:
    """May a reply that arrives later still finish this failed request?

    A request that failed while waiting for an answer that was already sent
    may still be answered on the server — that is the recovery `resume` exists
    for. A request that was never sent is `ask`'s to send again, and a request
    whose end was confirmed (`cancelled`) is over: nothing rewrites it (PR #48
    review, finding 2).
    """
    return (
        receipt.state is ReceiptState.failed
        and receipt.submitted is not Submitted.no
        and (receipt.outcome or "") not in TERMINAL_OUTCOMES
    )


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
