"""The receipt store: one JSON file per request id, written atomically.

`src/receipt.rs` in the Rust reference is this module. The rules it enforces
are the contract's (`contract.json` → `receipts`), not this file's:

- a receipt is claimed BEFORE anything is sent, so a crash still leaves the
  evidence that the prompt may have gone out;
- the claim is exclusive, so two processes racing on one id cannot both send;
- the file is replaced by rename, so a reader never sees half a receipt;
- an id whose request may have reached ChatGPT is never freed — the decision
  is `domain.models.may_send`, and this layer only stores it.

Everything here is filesystem and process inspection. What to do with a
receipt is the application layer's business.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ..domain.errors import ErrorKind, RequestStatus, Submitted
from ..domain.lifecycle import busy, resume_plan
from ..domain.models import (
    CommandOutcome,
    ErrorInfo,
    OwnerState,
    Receipt,
    ReceiptState,
    ReceiptWriteError,
    ResumeClaim,
    ResumeStatus,
    can_close,
    may_send,
    merge_submitted,
    owner_holds,
    recoverable,
    valid_request_id,
)
from .atomic import fsync_dir, write_atomic
from .filelock import file_lock, lock_path
from .paths import Paths
from .process import owner_state, self_create_time

__all__ = [
    "OWNER_CREATE_TIME",
    "OWNER_MCP",
    "ReceiptStore",
    "now_secs",
    "receipt_lock_path",
]

#: The `owner` value of a request held by a long-lived `agent-mcp` server: its
#: pid is the whole server, so a signal would end every request it holds, and
#: it is cancelled through its marker file instead.
OWNER_MCP = "mcp"

#: When the process that owns the request started, next to its pid.
#:
#: A pid is not an identity: the operating system reuses it, and the next run
#: of the same program may get the pid of the run before it. The creation
#: time is what tells the two apart, so a receipt that records it can be
#: checked against the process table (PR #48 review, round twelve, finding 2).
OWNER_CREATE_TIME = "owner_create_time"


def receipt_lock_path(receipt: Path) -> Path:
    """The lock file beside a receipt (`<id>.json.lock`)."""
    return lock_path(receipt)


def now_secs() -> int:
    """The contract's timestamps are Unix seconds."""
    return int(time.time())


class ReceiptStore:
    """The receipts of one state directory."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths

    # -- reading ---------------------------------------------------------

    def path(self, request_id: str) -> Path:
        """`requests/<id>.json` (`contract.json` → `paths.receipts`)."""
        return self.paths.receipt(request_id)

    def load(self, request_id: str) -> Receipt | None:
        """The receipt, or `None` when there is none (or it is unreadable)."""
        return self.load_unreadable(request_id)[0]

    def load_unreadable(self, request_id: str) -> tuple[Receipt | None, bool]:
        """The receipt, and whether a file exists that is not a readable one.

        The two are different answers and claim() needs both: no file means
        the id is free, while a file that will not parse is a receipt whose
        promise is unknown — a crash can leave exactly that — so it can never
        be treated as permission to send.
        """
        try:
            body = self.path(request_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None, False
        except (OSError, UnicodeDecodeError):
            # It exists (or we cannot tell) and cannot be read as a receipt:
            # unknown, which is never permission to send.
            return None, True
        receipt = _parse(body, request_id)
        return receipt, receipt is None

    # -- claiming --------------------------------------------------------

    def claim(self, request_id: str, *, owner: str | None = None, token: str | None = None) -> bool:
        """Create the receipt if the id is free or provably unsent.

        Returns whether a send may go ahead. An id that already holds a
        receipt is reused only when that receipt proves nothing was sent
        (`may_send`); a receipt that cannot be read proves nothing, so it
        counts as taken.
        """
        fresh = Receipt(
            request_id=request_id,
            state=ReceiptState.accepted,
            submitted=Submitted.no,
            pid=os.getpid(),
            created_at=now_secs(),
            updated_at=now_secs(),
            extra=_owned_extra({"owner": owner, "owner_token": token} if owner else {}),
        )
        path = self.path(request_id)
        try:
            if _create_new(path, fresh):
                return True
            # The id is taken. Deciding whether it may be reused is a
            # read-check-write that two processes can interleave, so it runs
            # under the receipt's lock and re-reads the receipt inside it:
            # otherwise both would see the same old `failed/no` and both would
            # send.
            with self._locked(request_id):
                existing, unreadable = self.load_unreadable(request_id)
                if unreadable or not may_send(existing):
                    return False
                self._save(fresh)
                return True
        except OSError as exc:
            # A lock that cannot be taken, a receipt that cannot be read or
            # written: the state of the request is unknown, which is not the
            # same as "the id is free" (PR #48 review, round three, finding 3).
            raise ReceiptWriteError(f"could not claim the request {request_id}: {exc}") from exc

    def _save(self, receipt: Receipt) -> None:
        """Replace the receipt atomically (temp file, fsync, rename).

        Private on purpose: the store owns the receipt lifecycle, so the
        application layer has no way to write a receipt that skipped the
        transition check (PR #48 review, issue 1).


        The file is chosen by the receipt's own id. `_parse` refuses a receipt
        whose id differs from the file it came from, so a value read from disk
        can never redirect a write into another request's file.
        """
        path = self.path(receipt.request_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            write_atomic(path, json.dumps(receipt.to_json(), indent=2, ensure_ascii=False))
        except OSError as exc:
            # A receipt that cannot be written is not a receipt: the caller has
            # to say so, because the state of the request is then unknown
            # (PR #48 review, issue 3).
            raise ReceiptWriteError(f"could not save the receipt {path}: {exc}") from exc

    def _locked(self, request_id: str) -> AbstractContextManager[None]:
        """Hold this receipt's cross-process lock."""
        return file_lock(self.path(request_id))

    # -- the lifecycle ---------------------------------------------------

    def owner(self, receipt: Receipt) -> OwnerState:
        """What is known about the process that owns the receipt."""
        return owner_state(receipt.pid, _owner_create_time(receipt))

    def claim_resume(self, request_id: str) -> ResumeClaim:
        """Take ownership of a request to wait for its reply, atomically.

        The eligibility check, the ownership check and the write are one
        critical section, and the decision comes back with the receipt it was
        made on. A caller that read the receipt before the claim therefore
        cannot act on a state that has changed since: a request that finished
        in between is reported, never waited for, and the conversation to
        attach to is the one the claimed receipt names (PR #48 review, round
        three, finding 1).

        A request that is over is not claimed at all: its pid and timestamp
        stay as they are. A failure that may still be answered is a recovery —
        it keeps its state and outcome, and only the ownership changes, so
        that the answer can close it (`can_close`).
        """
        try:
            with self._locked(request_id):
                current, unreadable = self.load_unreadable(request_id)
                if unreadable or current is None:
                    return ResumeClaim(status=ResumeStatus.refused)
                owner = owner_state(current.pid, _owner_create_time(current))
                decision = resume_plan(current, owner)
                if isinstance(decision, CommandOutcome):
                    # The request is over, or cannot be resumed: nothing is
                    # written, so the receipt keeps its owner and its stamp.
                    return ResumeClaim(
                        status=_claim_status(decision),
                        receipt=current,
                        outcome=decision,
                    )
                if current.pid and owner_holds(owner):
                    # A live owner holds it, whatever the plan says: two waits
                    # on one conversation would both look like its owner. An
                    # owner that could not be identified holds it too: nobody
                    # may take a request somebody else may still be working on.
                    return ResumeClaim(
                        status=ResumeStatus.busy,
                        receipt=current,
                        outcome=busy(current),
                    )
                taken = Receipt(
                    **{
                        **_fields(current),
                        "state": _claimed_state(current.state),
                        "pid": os.getpid(),
                        "updated_at": now_secs(),
                        "extra": _owned_extra(current.extra),
                    }
                )
                self._save(taken)
                return ResumeClaim(
                    status=ResumeStatus.claimed,
                    receipt=current,
                    claimed=taken,
                    conversation_id=decision,
                )
        except OSError as exc:
            # A lock that cannot be taken and a receipt that cannot be written
            # are persistence failures, not "somebody else holds it": saying
            # `busy` here would hide a broken state directory (PR #48 review,
            # issue 3).
            raise ReceiptWriteError(f"could not claim the request {request_id}: {exc}") from exc

    def release_resume(
        self, request_id: str, *, claimed: Receipt, previous: Receipt
    ) -> Receipt | None:
        """Give a request back: this process stops looking like its owner.

        A rollback, not a step of the lifecycle: the receipt goes back to the
        pid and the state it had before this process took it. It happens only
        while the claim still stands — the receipt is in the state this
        process left it in, with the same outcome, and is still owned here. A
        request that ended meanwhile (a confirmed `cancelled`, a `failed`
        another run recorded) keeps the outcome it recorded: a rollback must
        never resurrect a request that is over (PR #48 review, round three,
        finding 2).
        """

        def change(receipt: Receipt) -> Receipt | None:
            if receipt.state is not claimed.state or receipt.outcome != claimed.outcome:
                return None  # the receipt changed since our claim: it is not ours to undo
            if receipt.pid != os.getpid():
                return None  # somebody else owns it now
            return Receipt(
                **{
                    **_fields(receipt),
                    "pid": previous.pid,
                    "state": previous.state,
                    "extra": _released_extra(receipt.extra, previous.extra),
                }
            )

        return self._apply(request_id, change)

    def note_attempt(self, request_id: str, attempts: int, omitted: int) -> Receipt | None:
        """Record how many rejected attempts this request has taken.

        One id covers every confirmed-rejection retry (#33), so the count is
        diagnostic metadata on the one receipt, not a receipt per attempt.
        """

        def change(receipt: Receipt) -> Receipt:
            return Receipt(
                **{
                    **_fields(receipt),
                    "extra": {**receipt.extra, "attempts": attempts, "omitted": omitted},
                }
            )

        return self._apply(request_id, change)

    def finish(
        self,
        request_id: str,
        *,
        status: str,
        submitted: Submitted | None = None,
        error: ErrorInfo | None = None,
        conversation_id: str | None = None,
    ) -> Receipt | None:
        """Close the request with its outcome, in one locked operation.

        A reply that exists — `completed`, and also `schema_violation` and
        `unparseable`, which are answers that failed processing — means the
        prompt was sent and the request is over, whatever state it was in. One
        operation, not a "mark it submitted" write followed by this one: the
        read, the decision about the submission and the write are one thing,
        and the transition is checked against the lifecycle instead of being
        trusted to the caller (PR #48 review, finding 1).

        A request that had already ended keeps the outcome it recorded: a late
        write does not reopen a finished request. The one exception is the
        recovery a `resume` performs — a failed request that was only waiting
        for an answer is finished by the answer that arrived. `submitted` is
        never downgraded.
        """
        replied = status in ("completed", "schema_violation", "unparseable")
        landed = Submitted.yes if replied else (submitted or Submitted.unknown)

        def change(receipt: Receipt) -> Receipt | None:
            if receipt.state is ReceiptState.completed:
                return None  # a late write does not reopen a finished request
            # A terminal error is not rewritten; only a failure that was
            # waiting for an answer may be finished by that answer.
            if receipt.state is ReceiptState.failed and not (replied and recoverable(receipt)):
                return None
            target = ReceiptState.completed if replied else ReceiptState.failed
            final = merge_submitted(receipt.submitted, landed)
            if not can_close(receipt, target, submitted=final):
                return None
            recorded = receipt.error
            if error is not None:
                recorded = error
            elif replied:
                recorded = None  # the answer supersedes the failure it waited for
            return Receipt(
                **{
                    **_fields(receipt),
                    "state": target,
                    "submitted": final,
                    "outcome": status,
                    "error": recorded,
                    "conversation_id": conversation_id or receipt.conversation_id,
                }
            )

        return self._apply(request_id, change)

    def record_stop(
        self, request_id: str, *, status: str, conversation_id: str | None = None
    ) -> Receipt | None:
        """Record what a stop achieved, in one locked operation.

        A confirmed stop is the request's outcome; a stop nobody confirmed is
        `cancel_requested`, which is also what a later `cancel` and `status`
        must report. A conversation with nothing left to stop is the completed
        request it already was — and a request that was already over is never
        rewritten (PR #48 review, finding 7).
        """
        over = status == "already_finished"

        def change(receipt: Receipt) -> Receipt | None:
            if receipt.state in (ReceiptState.completed, ReceiptState.failed):
                return None
            target = ReceiptState.completed if over else ReceiptState.failed
            if not can_close(receipt, target):
                return None
            return Receipt(
                **{
                    **_fields(receipt),
                    "state": target,
                    "outcome": "completed" if over else status,
                    "conversation_id": receipt.conversation_id or conversation_id,
                }
            )

        return self._apply(request_id, change)

    def _apply(
        self, request_id: str, change: Callable[[Receipt], Receipt | None]
    ) -> Receipt | None:
        """Read, change, write — under the lock.

        The store owns the receipt lifecycle: the read, the decision and the
        write are one operation, so two runs cannot interleave them. `change`
        returns the receipt to write, or `None` to leave the receipt as it is.
        """
        try:
            with self._locked(request_id):
                current = self.load(request_id)
                if current is None:
                    raise ReceiptWriteError(
                        f"the receipt {self.path(request_id)} is missing; its state was not updated"
                    )
                changed = change(current)
                if changed is None or changed == current:
                    return current
                updated = Receipt(**{**_fields(changed), "updated_at": now_secs()})
                self._save(updated)
                return updated
        except OSError as exc:
            raise ReceiptWriteError(f"could not update the receipt {request_id}: {exc}") from exc

    def cancel_marker(self, request_id: str, token: str) -> Path:
        """`requests/<id>.<token>.cancel` (`contract.json` → `paths.cancel_marker`).

        The token is part of the NAME, so each run watches and removes only
        its own marker: a refused duplicate, a stale marker from an earlier run
        and a later retry cannot act on each other's.
        """
        if not valid_request_id(request_id):
            raise ValueError(f"invalid request id: {request_id!r}")
        return self.paths.requests_dir / f"{request_id}.{token}.cancel"


def _claim_status(outcome: CommandOutcome) -> ResumeStatus:
    """The kind of refusal a claim came back with."""
    if outcome.status is RequestStatus.busy:
        return ResumeStatus.busy
    if outcome.status is RequestStatus.already_finished:
        return ResumeStatus.finished
    return ResumeStatus.refused


def _owned_extra(extra: Mapping[str, Any]) -> dict[str, Any]:
    """The extra fields of a receipt this process owns.

    The creation time of this process goes next to its pid, so that a later
    run can tell it from another process that inherited the pid.
    """
    started = self_create_time()
    if started is None:
        return dict(extra)
    return {**extra, OWNER_CREATE_TIME: started}


def _released_extra(current: Mapping[str, Any], previous: Mapping[str, Any]) -> dict[str, Any]:
    """The extra fields of a receipt that is given back.

    The creation time goes back to the owner it belonged to: a rollback that
    left our own time there would describe a process that never owned the
    request.
    """
    extra = dict(current)
    started = previous.get(OWNER_CREATE_TIME)
    if started is None:
        extra.pop(OWNER_CREATE_TIME, None)
    else:
        extra[OWNER_CREATE_TIME] = started
    return extra


def _owner_create_time(receipt: Receipt) -> float | None:
    """When the process that owns the receipt started, if it was recorded."""
    value = receipt.extra.get(OWNER_CREATE_TIME)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _claimed_state(state: ReceiptState) -> ReceiptState:
    """The state a claimed receipt carries while the wait lasts.

    A failure that may still be answered keeps its state: the answer closes
    it (`can_close`), and a rollback puts it back exactly as it was. Anything
    else is in flight, which is what `submitted` says.
    """
    return ReceiptState.failed if state is ReceiptState.failed else ReceiptState.submitted


def _fields(receipt: Receipt) -> dict[str, Any]:
    """The constructor arguments of a receipt, without `updated_at`."""
    return {
        "request_id": receipt.request_id,
        "state": receipt.state,
        "submitted": receipt.submitted,
        "outcome": receipt.outcome,
        "conversation_id": receipt.conversation_id,
        "pid": receipt.pid,
        "error": receipt.error,
        "created_at": receipt.created_at,
        "updated_at": receipt.updated_at,
        "extra": dict(receipt.extra),
    }


def _create_new(path: Path, receipt: Receipt) -> bool:
    """Write the receipt only if none exists. Atomic: the open is exclusive."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = path.open("x", encoding="utf-8")
    except FileExistsError:
        return False
    with handle:
        json.dump(receipt.to_json(), handle, indent=2, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    # The claim is the one write that must not be lost: it is what proves a
    # crash did not send the prompt.
    fsync_dir(path.parent)
    return True


def _parse(body: str, request_id: str) -> Receipt | None:
    """A receipt read from disk, or `None` when it is not one.

    Total by design: a receipt that a crash left half-written, that holds a
    string where a number goes, or that carries a negative timestamp is not a
    receipt. Raising here would turn "this receipt is unreadable" — which the
    claim path handles by refusing to send — into a traceback that takes
    `status`, `resume` and `cancel` down with it (PR #48 review, finding 3).
    """
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        state = ReceiptState(str(payload.get("state", ReceiptState.accepted)))
        submitted = Submitted(str(payload.get("submitted", Submitted.no)))
    except ValueError:
        return None
    # A receipt is the file it is in. One that names a different request is
    # not "a receipt for this id with a different name": writing it back would
    # land in THAT request's file, so two requests could be confused and a
    # resume could attach to the wrong conversation (PR #48 review, finding 2).
    named = payload.get("request_id")
    if named is not None and str(named) != request_id:
        return None
    typed = list(Receipt.__dataclass_fields__)
    extra = {key: value for key, value in payload.items() if key not in typed}
    try:
        return Receipt(
            request_id=request_id,
            state=state,
            submitted=submitted,
            outcome=_optional_str(payload.get("outcome")),
            conversation_id=_optional_str(payload.get("conversation_id")),
            pid=_count(payload.get("pid")),
            error=_error_from(payload.get("error")),
            created_at=_count(payload.get("created_at")),
            updated_at=_count(payload.get("updated_at")),
            # Everything the typed fields do not cover: `owner`, `owner_token`,
            # `attempts`. A receipt written by the Rust binary round-trips.
            extra=extra,
        )
    except (TypeError, ValueError):
        return None


def _count(value: Any) -> int:
    """A non-negative integer field: a pid or a timestamp."""
    if value is None or isinstance(value, bool):
        return 0
    number = int(value)
    return number if number >= 0 else 0


def _error_from(value: Any) -> ErrorInfo | None:
    if not isinstance(value, dict):
        return None
    kind = str(value.get("kind") or ErrorKind.error)
    try:
        typed = ErrorKind(kind)
    except ValueError:
        typed = ErrorKind.error
    return ErrorInfo(kind=typed, message=str(value.get("message") or ""))


def _optional_str(value: Any) -> str | None:
    return None if value is None else str(value)
