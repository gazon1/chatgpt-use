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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..domain.errors import ErrorKind, Submitted
from ..domain.models import (
    Receipt,
    ReceiptState,
    may_send,
    merge_submitted,
    valid_request_id,
)
from .paths import Paths
from .surface_lock import _try_lock as try_lock
from .surface_lock import _unlock as unlock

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

#: How often a writer retries the receipt lock. The critical section is one
#: small file's read-modify-write, so a short pause is a short wait.
_LOCK_PAUSE = 0.01


def receipt_lock_path(receipt: Path) -> Path:
    """The lock file beside a receipt (`<id>.json.lock`).

    A lock file is never unlinked: the OS releases the lock when the
    descriptor closes, so a killed holder cannot leave it stale — and
    unlinking it would let a third process lock a new inode while the old
    holder still holds the old one.
    """
    return receipt.with_suffix(".json.lock")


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
        """The receipt, or `None` when there is none (or it is unreadable).

        An unreadable receipt proves nothing, and the caller treats it as
        taken rather than free — so this does not distinguish the two.
        """
        try:
            body = self.path(request_id).read_text(encoding="utf-8")
        except OSError:
            return None
        return _parse(body, request_id)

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
        if not may_send(self.load(request_id)):
            return False
        self.save(fresh)
        return True

    def save(self, receipt: Receipt) -> None:
        """Replace the receipt atomically (temp file, fsync, rename)."""
        path = self.path(receipt.request_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".json.{os.getpid()}.tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(receipt.to_json(), handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)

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

    @contextmanager
    def _locked(self, request_id: str) -> Iterator[None]:
        """A cross-process lock on one receipt, from the OS.

        The read-modify-write of a receipt is the one place two runs can lose
        each other's update, so it is serialized with the same primitive the
        surface lock uses (`fcntl.flock` / `msvcrt.locking`). A lock that
        cannot be taken is raised: an update that silently ran unlocked would
        be exactly the lost update this exists to prevent.
        """
        path = receipt_lock_path(self.path(request_id))
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a+b")  # noqa: SIM115 - the context manager closes it
        try:
            while not try_lock(handle.fileno()):
                time.sleep(_LOCK_PAUSE)
            yield
        finally:
            try:
                unlock(handle.fileno())
            finally:
                handle.close()

    # -- the lifecycle ---------------------------------------------------

    def alive(self, pid: int) -> bool:
        """Is `pid` still a chatgpt-use process? The store's owner check."""
        return owner_alive(pid)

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
        """Close the receipt with the turn's outcome.

        A reply that exists (even one that failed validation) means the turn
        completed and the prompt was sent; otherwise the failure says how far
        it got. `submitted` is never downgraded.
        """
        replied = status in ("completed", "schema_violation", "unparseable")
        landed = Submitted.yes if replied else (submitted or Submitted.unknown)

        def change(receipt: Receipt) -> Receipt:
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

        return self.update(request_id, change)

    def cancel_marker(self, request_id: str, token: str) -> Path:
        """`requests/<id>.<token>.cancel` (`contract.json` → `paths.cancel_marker`).

        The token is part of the NAME, so each run watches and removes only
        its own marker: a refused duplicate, a stale marker from an earlier
        run and a later retry cannot act on each other's.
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
    return True


def _parse(body: str, request_id: str) -> Receipt | None:
    """A receipt read from disk, or `None` when it is not one."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        state = ReceiptState(str(payload.get("state", ReceiptState.accepted)))
        submitted = Submitted(str(payload.get("submitted", Submitted.no)))
    except ValueError:
        return None
    error = payload.get("error")
    typed = list(Receipt.__dataclass_fields__)
    return Receipt(
        request_id=str(payload.get("request_id", request_id)),
        state=state,
        submitted=submitted,
        outcome=_optional_str(payload.get("outcome")),
        conversation_id=_optional_str(payload.get("conversation_id")),
        pid=int(payload.get("pid") or 0),
        error=_error_from(error),
        created_at=int(payload.get("created_at") or 0),
        updated_at=int(payload.get("updated_at") or 0),
        # Everything the typed fields do not cover: `owner`, `owner_token`,
        # `attempts`. A receipt written by the Rust binary round-trips.
        extra={key: value for key, value in payload.items() if key not in typed},
    )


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
