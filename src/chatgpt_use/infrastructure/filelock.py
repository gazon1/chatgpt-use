"""A cross-process lock on one small state file.

Two writers of the same file — a receipt's read-modify-write, the account
cooldown's — can otherwise read the same old value and each write its own,
losing one of them. The lock here is the repository's existing primitive
(`fcntl.flock` / `msvcrt.locking`, from `surface_lock`), over a sidecar file
so the state file itself stays replaceable by rename.

A lock that cannot be taken raises: an update that silently ran unlocked is
exactly the lost update this exists to prevent.
"""

from __future__ import annotations

import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from .surface_lock import _try_lock as try_lock
from .surface_lock import _unlock as unlock

__all__ = ["LOCK_PAUSE", "LockTimeoutError", "file_lock", "lock_path"]

#: How often a writer retries. The critical section is one small file's
#: read-modify-write, so a short pause is a short wait.
LOCK_PAUSE = 0.01


class LockTimeoutError(TimeoutError):
    """The lock could not be acquired before the deadline."""


def lock_path(target: Path) -> Path:
    """The lock file beside `target` (`<name>.lock`).

    A lock file is never unlinked: the OS releases the lock when the
    descriptor closes, so a killed holder cannot leave it stale — and
    unlinking it would let a third process lock a new inode while the old
    holder still holds the old one.
    """
    return target.with_suffix(f"{target.suffix}.lock")


@contextmanager
def file_lock(target: Path, *, timeout: float | None = None) -> Generator[None]:
    """Hold an exclusive cross-process lock on `target`.

    `timeout=None` waits forever (the historic behavior). A finite timeout
    raises `LockTimeoutError` so callers can report a controlled busy/error
    instead of blocking indefinitely.
    """
    path = lock_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")  # noqa: SIM115 - the context manager closes it
    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    try:
        while not try_lock(handle.fileno()):
            if deadline is not None and time.monotonic() >= deadline:
                raise LockTimeoutError(f"timed out waiting for lock: {path}")
            time.sleep(LOCK_PAUSE)
        yield
    finally:
        try:
            unlock(handle.fileno())
        finally:
            handle.close()
