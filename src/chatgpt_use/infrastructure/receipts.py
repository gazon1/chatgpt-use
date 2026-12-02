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
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ..domain.errors import ErrorKind, Submitted
from ..domain.models import (
    Receipt,
    ReceiptState,
    can_transition,
    may_send,
    merge_submitted,
    valid_request_id,
)
from .atomic import fsync_dir, write_atomic
from .filelock import file_lock, lock_path
from .paths import Paths

__all__ = [
    "OWNER_MCP",
    "ReceiptStore",
    "now_secs",
    "owner_alive",
    "receipt_lock_path",
]

#: The `owner` value of a request held by a long-lived `agent-mcp` server: its
#: pid is the whole server, so a signal would end every request it holds, and
#: it is cancelled through its marker file instead.
OWNER_MCP = "mcp"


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
            extra={"owner": owner, "owner_token": token} if owner else {},
        )
        path = self.path(request_id)
        if _create_new(path, fresh):
            return True
        # The id is taken. Deciding whether it may be reused is a
        # read-check-write that two processes can interleave, so it runs under
        # the receipt's lock and re-reads the receipt inside it: otherwise both
        # would see the same old `failed/no` and both would send.
        with self._locked(request_id):
            existing, unreadable = self.load_unreadable(request_id)
            if unreadable or not may_send(existing):
                return False
            self.save(fresh)
            return True

    def save(self, receipt: Receipt) -> None:
        """Replace the receipt atomically (temp file, fsync, rename).

        The file is chosen by the receipt's own id. `_parse` refuses a receipt
        whose id differs from the file it came from, so a value read from disk
        can never redirect a write into another request's file.
        """
        path = self.path(receipt.request_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps(receipt.to_json(), indent=2, ensure_ascii=False))

    def update(self, request_id: str, change: Callable[[Receipt], Receipt]) -> Receipt | None:
        """Read, change, write — under a lock, so two runs cannot clobber.

        Best effort like the Rust reference: a receipt that cannot be updated
        must not fail the turn it describes, so the failure is only reported.
        """
        try:
            with self._locked(request_id):
                current = self.load(request_id)
                if current is None:
                    print(
                        f"warning: receipt {self.path(request_id)} is missing; not updated",
                        file=sys.stderr,
                    )
                    return None
                changed = change(current)
                if changed == current:
                    return current
                # The lifecycle is the contract's (`contract.json` →
                # `receipts.states`), and this is the one place every write
                # goes through — so this is where it is enforced. A transition
                # the state machine forbids is refused here rather than trusted
                # to whichever caller produced it (PR #48 review, round eight).
                if changed.state is not current.state and not can_transition(
                    current.state, changed.state
                ):
                    print(
                        f"warning: refusing to move receipt {request_id} from "
                        f"{current.state} to {changed.state}; it is not a legal transition",
                        file=sys.stderr,
                    )
                    return current
                updated = Receipt(
                    **{
                        **_fields(changed),
                        "updated_at": now_secs(),
                    }
                )
                self.save(updated)
                return updated
        except OSError as exc:
            print(f"warning: could not update receipt: {exc}", file=sys.stderr)
            return None

    def _locked(self, request_id: str) -> AbstractContextManager[None]:
        """Hold this receipt's cross-process lock."""
        return file_lock(self.path(request_id))

    # -- the lifecycle ---------------------------------------------------

    def alive(self, pid: int) -> bool:
        """Is `pid` still a chatgpt-use process? The store's owner check."""
        return owner_alive(pid)

    def claim_resume(self, request_id: str) -> Receipt | None:
        """Take ownership of a request to wait for its reply, atomically.

        `None` means another live process holds it, or it cannot be taken:
        the caller reports `busy` instead of attaching. The eligibility check
        and the write are one critical section — two `resume` runs racing on
        the same receipt would otherwise both read a dead owner, both decide
        they may attach, and both open a session on one conversation, with the
        last writer's pid lying about who is really working (PR #48 review,
        finding 1).
        """
        try:
            with self._locked(request_id):
                current, unreadable = self.load_unreadable(request_id)
                if unreadable or current is None:
                    return None
                # A live owner is somebody else's request, whatever its state.
                # Our own pid counts too: the same process can hold a receipt
                # for a request that a different command of ours is serving, and
                # two awaits on one conversation is exactly what this prevents.
                if current.pid and owner_alive(current.pid):
                    return None
                # A request that already ended is read, never re-opened: taking
                # it would turn `completed` back into `submitted` and make a
                # later `cancel` or `status` see work that is not happening.
                settled = current.state in (ReceiptState.completed, ReceiptState.failed)
                taken = Receipt(
                    **{
                        **_fields(current),
                        "state": current.state if settled else ReceiptState.submitted,
                        "pid": os.getpid(),
                        "updated_at": now_secs(),
                    }
                )
                self.save(taken)
                return taken
        except OSError as exc:
            print(f"warning: could not claim the request: {exc}", file=sys.stderr)
            return None

    def mark_submitted(self, request_id: str, conversation_id: str | None) -> Receipt | None:
        """Record that the prompt reached ChatGPT, and which chat it is in.

        The submission is never downgraded (`merge_submitted`), and the
        conversation id is recorded only when one is known.
        """

        def change(receipt: Receipt) -> Receipt:
            return Receipt(
                **{
                    **_fields(receipt),
                    "state": ReceiptState.submitted,
                    "submitted": merge_submitted(receipt.submitted, Submitted.yes),
                    "conversation_id": conversation_id or receipt.conversation_id,
                }
            )

        return self.update(request_id, change)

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

        return self.update(request_id, change)

    def finish(
        self,
        request_id: str,
        *,
        status: str,
        submitted: Submitted | None = None,
        error: str | None = None,
        conversation_id: str | None = None,
    ) -> Receipt | None:
        """Close the request with its outcome, in one step.

        A reply that exists — `completed`, and also `schema_violation` and
        `unparseable`, which are answers that failed processing — means the
        prompt was sent and the request is over, whatever state it was in. One
        operation, not `mark_submitted()` then `finish()`: the transition table
        forbids `accepted → completed`, so a caller holding an answer cannot
        report it by walking the state machine, and two writes are not one
        (PR #48 review, round nine).

        A request that had already ended keeps the outcome it recorded: a late
        write does not reopen a finished request. `submitted` is never
        downgraded.
        """
        replied = status in ("completed", "schema_violation", "unparseable")
        landed = Submitted.yes if replied else (submitted or Submitted.unknown)

        def change(receipt: Receipt) -> Receipt:
            if receipt.state in (ReceiptState.completed, ReceiptState.failed):
                # The request is over; a late write does not reopen it.
                return receipt
            return Receipt(
                **{
                    **_fields(receipt),
                    "state": ReceiptState.completed if replied else ReceiptState.failed,
                    "submitted": merge_submitted(receipt.submitted, landed),
                    "outcome": status,
                    "error": (None if error is None else _error_for(receipt.error, error)),
                    "conversation_id": conversation_id or receipt.conversation_id,
                }
            )

        # Closing a request is a terminal operation, not a step in the state
        # machine: it applies the end state directly. `update`'s per-step guard
        # exists to stop a caller wandering between steps, which is a different
        # concern.
        return self._write(request_id, change)

    def _write(self, request_id: str, change: Callable[[Receipt], Receipt]) -> Receipt | None:
        """Read, change, write — under the lock, without the per-step guard."""
        try:
            with self._locked(request_id):
                current = self.load(request_id)
                if current is None:
                    print(
                        f"warning: receipt {self.path(request_id)} is missing; not updated",
                        file=sys.stderr,
                    )
                    return None
                changed = change(current)
                if changed == current:
                    return current
                updated = Receipt(**{**_fields(changed), "updated_at": now_secs()})
                self.save(updated)
                return updated
        except OSError as exc:
            print(f"warning: could not update receipt: {exc}", file=sys.stderr)
            return None

    def cancel_marker(self, request_id: str, token: str) -> Path:
        """`requests/<id>.<token>.cancel` (`contract.json` → `paths.cancel_marker`).

        The token is part of the NAME, so each run watches and removes only
        its own marker: a refused duplicate, a stale marker from an earlier run
        and a later retry cannot act on each other's.
        """
        if not valid_request_id(request_id):
            raise ValueError(f"invalid request id: {request_id!r}")
        return self.paths.requests_dir / f"{request_id}.{token}.cancel"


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


def _error_for(previous: Any, message: str) -> Any:
    """The error a finished receipt carries: its kind, with the new message."""
    from ..domain.models import ErrorInfo  # local: keeps the import list honest

    kind = getattr(previous, "kind", None) or ErrorKind.error
    return ErrorInfo(kind=kind, message=message)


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


def _error_from(value: Any) -> Any:
    from ..domain.models import ErrorInfo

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


def owner_alive(pid: int) -> bool:
    """Is `pid` still a chatgpt-use process?

    Pids are reused, and `cancel` signals this pid, so a live process that is
    something else must not count. The Rust reference asks the OS for the
    process name (`ps` / `tasklist`); this does the same, and additionally
    reads `/proc` where it exists — cheaper, and it is the platform the
    tests run on.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        return _windows_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return _named_right(pid)


def _named_right(pid: int) -> bool:
    """Does `/proc` agree that this pid is a chatgpt-use process?

    Without `/proc` the liveness check above is all there is: the pid exists,
    which is what the caller needs to know before deciding a request is
    running.
    """
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return True
    return b"chatgpt-use" in cmdline or not cmdline


def _windows_alive(pid: int) -> bool:
    """`tasklist` says whether the pid lives, and whether it is ours."""
    try:
        out = subprocess.run(  # noqa: S603 - a fixed argument list
            ["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and "chatgpt-use" in out.stdout.lower()
