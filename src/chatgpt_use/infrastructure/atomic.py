"""One durable atomic write, shared by the receipts and the cooldown.

Both files are the same kind of thing: a small JSON document that must
survive a crash, must never be read half-written, and must be replaceable
while another process reads it. So the write is done the same way in one
place — temp file in the same directory, write, flush + `fsync`, rename, then
`fsync` the directory so the rename itself survives.

This is deliberately not a storage framework: it writes one file, it does not
know what is in it, and it does not keep a copy.
"""

from __future__ import annotations

import contextlib
import errno
import os
from pathlib import Path

__all__ = ["fsync_dir", "write_atomic"]

#: The errors that mean "this platform cannot sync a directory", not "the disk
#: failed". A file system that refuses the call answers with EINVAL or
#: ENOTSUP, and those are ignored everywhere. On POSIX a directory that
#: cannot be opened is a real problem (EACCES, EPERM — a process may be
#: allowed to rename files in it and not allowed to read it), and a durable
#: write that skipped the sync did not happen, so those are raised.
_UNSUPPORTED = frozenset(
    code
    for code in (
        getattr(errno, "EINVAL", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    )
    if code is not None
)

#: On Windows a directory cannot be synced at all, and the refusals it
#: answers with are expected rather than a sign of a broken disk.
_UNSUPPORTED_WINDOWS = _UNSUPPORTED | frozenset(
    code
    for code in (
        getattr(errno, "EBADF", None),
        getattr(errno, "EACCES", None),
        getattr(errno, "EPERM", None),
    )
    if code is not None
)


def _unsupported(exc: OSError) -> bool:
    allowed = _UNSUPPORTED_WINDOWS if os.name == "nt" else _UNSUPPORTED
    return exc.errno in allowed


def fsync_dir(directory: Path) -> None:
    """Make a rename in `directory` durable.

    A rename is a change to the directory, so the directory has to be synced
    too — otherwise the file's contents are on disk but the name is not, and a
    crash can lose the rename. Not every platform lets a directory be synced
    (Windows does not), and there the rename is as durable as the platform
    allows, so a refusal is not an error.

    A refusal and a failure are different things: an unsupported platform is
    ignored, a real I/O error is raised, because a write whose rename was not
    confirmed is not a durable write (PR #48 review, round three, finding 4).
    """
    try:
        handle = os.open(directory, os.O_RDONLY)
    except OSError as exc:
        if _unsupported(exc):
            return
        raise
    try:
        os.fsync(handle)
    except OSError as exc:
        if not _unsupported(exc):
            raise
    finally:
        os.close(handle)


def write_atomic(path: Path, text: str) -> None:
    """Write `text` to `path`, so a reader sees the old file or the new one.

    The temp file is in the same directory as the target, because a rename
    across directories is a copy, and a copy is not atomic.
    """
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    fsync_dir(path.parent)
