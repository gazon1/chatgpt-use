"""The one cross-process lock: the shared ChatGPT surface.

ADR 0001: raw `fcntl.flock` on POSIX and `msvcrt.locking` on Windows, over
`~/.chatgpt-web.lock` — deliberately *outside* the state directory, because
what it guards is the shared ChatGPT surface and not this tool's state, and
other tools in the family lock the same file. The primitive is the one the
Rust binary uses, so the two implementations exclude each other during the
transition.

The lock file is never unlinked. The OS releases the lock when the holder's
descriptor closes, so a holder that is killed cannot leave the lock stale;
unlinking the file would let a third process lock a *new* inode while the old
holder still holds the old one.

The lock is taken before the browser is touched and released when the
channel closes — never per turn. The reasoning, the resource map and the
race scenarios are in `docs/browser-ownership.md` (#6).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import math
import os
from collections.abc import Callable
from pathlib import Path

from ..domain.errors import AppError, ErrorKind

__all__ = [
    "DEFAULT_WAIT_LIMIT",
    "POLL",
    "SurfaceLock",
    "holder_label",
]

#: How long a queued run waits for the surface before it gives up. The
#: caller's own turn budget is the natural bound, so the port passes
#: `max(--timeout, 1)` seconds; this is the fallback.
DEFAULT_WAIT_LIMIT = 60.0

#: How often the lock is tried while a run is queued.
POLL = 0.25


class SurfaceLock:
    """The lock on the shared ChatGPT surface.

    `busy_fail` refuses to queue: the run is told the surface is busy and
    stops. `cancelled` is polled while the run is queued, so a cancel
    request reaches a run that is still waiting.
    """

    def __init__(
        self,
        path: Path,
        *,
        busy_fail: bool = False,
        wait_limit: float = DEFAULT_WAIT_LIMIT,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.path = path
        self.busy_fail = busy_fail
        self.wait_limit = _wait_limit(wait_limit)
        self.cancelled = cancelled
        self._fd: int | None = None

    async def acquire(self) -> None:
        """Take the lock, waiting for it if that is what was asked for."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # NOT opened in append mode and NOT truncated: the holder line
            # is rewritten in place at offset 0, and truncating a locked
            # file is a sharing violation on Windows.
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            # Failing closed. The lock is the only thing that keeps two runs
            # off the shared ChatGPT surface at the same time, so a run that
            # cannot take it must not touch the browser. (The Rust reference
            # warns and continues here; `docs/browser-ownership.md` records
            # the divergence and the follow-up it owes.)
            raise AppError(
                ErrorKind.error,
                f"could not open the surface lock {self.path}: {exc}; "
                "refusing to touch the shared ChatGPT surface",
            ) from exc
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_limit
        try:
            while True:
                try:
                    taken = _try_lock(fd)
                except OSError as exc:
                    # Failing closed, like the open above: a lock that cannot
                    # be taken is not a free surface, and the browser must not
                    # be touched on the strength of a lock we do not hold.
                    raise AppError(
                        ErrorKind.error,
                        f"could not take the surface lock {self.path}: {exc}; "
                        "refusing to touch the shared ChatGPT surface",
                    ) from exc
                if taken:
                    self._fd = fd
                    _stamp(fd)
                    return
                if self.busy_fail:
                    raise AppError(
                        ErrorKind.busy,
                        f"{_holder(self.path)} is using ChatGPT; not waiting (--busy fail)",
                    )
                if self.cancelled is not None and self.cancelled():
                    raise AppError(
                        ErrorKind.cancelled,
                        "cancelled while queued for the ChatGPT window; nothing was sent",
                    )
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise AppError(
                        ErrorKind.busy,
                        f"gave up waiting {self.wait_limit:.0f}s for {_holder(self.path)} "
                        "to finish with ChatGPT; the surface is still busy",
                    )
                await asyncio.sleep(min(POLL, remaining))
        finally:
            # The descriptor belongs to the lock only once the lock is taken.
            # Every other way out of the wait — busy, cancelled, gave up, or
            # the task cancelled while it slept — closes it again.
            if self._fd is None:
                with contextlib.suppress(OSError):
                    os.close(fd)

    def release(self) -> None:
        """Give the lock back. The file stays; the OS does the rest."""
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            _unlock(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    async def __aenter__(self) -> SurfaceLock:
        await self.acquire()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.release()


def _wait_limit(wait_limit: float) -> float:
    """The wait limit in seconds. It has to be a real number of seconds.

    A limit that is not finite is not a limit: `inf` would queue forever and
    `nan` compares false against everything, so both would turn the wait off
    without saying so. A caller that passes one has made a mistake, and a
    mistake is worth a loud error.
    """
    value = float(wait_limit)
    if not math.isfinite(value):
        raise ValueError(f"wait_limit must be a finite number of seconds, not {wait_limit!r}")
    return max(value, 0.0)


def holder_label(contents: str) -> str:
    """Describe whoever holds the lock, from the file's first line.

    The contract with the other tools in the family is one line,
    `<tool> <pid>`. Anything else — an empty file, a stale remnant on a
    later line, a tool that stamped only its name, garbage — degrades to a
    usable phrase rather than failing: the point is a legible waiter line,
    and the lock itself is what provides safety.
    """
    first = (contents.splitlines() or [""])[0].strip()
    if not first:
        return "another chatgpt turn"
    parts = first.split(None, 1)
    if len(parts) == 2 and parts[1].strip().isdigit():
        return f"{parts[0]} (pid {parts[1].strip()})"
    return first


def _holder(path: Path) -> str:
    """The holder's label, read from the lock file."""
    try:
        return holder_label(path.read_text(errors="replace"))
    except OSError:
        return "another chatgpt turn"


def _try_lock(fd: int) -> bool:
    """Take the exclusive lock without waiting. False if somebody holds it.

    Only contention is a "false". Any other error — a filesystem that does
    not lock, a bad descriptor, a read-only mount — is a failure of the lock
    itself and is raised, so the caller can refuse to touch the browser
    instead of reporting a surface that is merely busy.
    """
    if os.name == "nt":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if _is_contention(exc):
                return False
            raise
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if _is_contention(exc):
            return False
        raise
    return True


def _is_contention(exc: OSError) -> bool:
    """Is this "somebody else holds it", or a failure of the lock itself?

    Only the errors a lock *can* report for "the lock is taken" count. On
    POSIX a non-blocking `flock` reports `EWOULDBLOCK` (which is `EAGAIN`);
    `EACCES` is the same story on some systems and on Windows' `msvcrt`.
    `EDEADLK` is a deadlock, not a contention, and a filesystem that fails
    with it has a broken lock, not a busy surface.
    """
    if exc.errno in (errno.EACCES, errno.EAGAIN):
        return True
    # Windows reports a locked region as ERROR_LOCK_VIOLATION (33) or
    # ERROR_SHARING_VIOLATION (32), whatever the errno says.
    return getattr(exc, "winerror", None) in (32, 33)


def _unlock(fd: int) -> None:
    """Give the lock back."""
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


def _stamp(fd: int) -> None:
    """Claim the lock by name, so the next waiter can say who it waits for.

    Best-effort: a lock we hold but could not stamp is still a good lock.
    """
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"chatgpt-use {os.getpid()}\n".encode())
    except OSError:
        pass
