"""The MCP auth token on disk, as the application's `AuthTokenStore` port.

`contract.json` → `paths.auth`: `~/.chatgpt-use/auth.json`, holding
`{"token": ..., "v": 1}`, owner-only on unix.

The write is atomic and never follows a symlink at the target:

- a temp file in the same directory is created with mode `0600` from the start
  (`O_EXCL`, so a pre-existing link cannot be written through), then renamed
  over the target — a reader sees either the old file or the new one, never a
  half-written one;
- the parent directory is made owner-only, because a `0644` directory plus a
  `0600` file still leaks the name and lets someone replace it.

Transcribed from `src/cmd/init.rs`, hardened where it was not.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
from pathlib import Path

__all__ = ["AUTH_VERSION", "FileTokenStore"]

#: The version marker the reference writes next to the token.
AUTH_VERSION = 1

#: The largest file that could plausibly hold the token. A real one is ~70
#: bytes; this is generous and still refuses a file someone redirected us at.
MAX_TOKEN_FILE_BYTES = 4_096


class FileTokenStore:
    """One token file: read it, or replace it atomically."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self) -> bool:
        return self.path.exists()

    def read(self) -> str | None:
        """The token, refusing to follow a link planted at the path."""
        body = _read_no_follow(self.path)
        if body is None:
            return None
        try:
            value = json.loads(body)
        except json.JSONDecodeError:
            return None
        token = value.get("token") if isinstance(value, dict) else None
        return token if isinstance(token, str) and token else None

    def write(self, token: str) -> None:
        """Write `token` atomically, owner-only, without following a link."""
        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True)
        _private_directory(directory)
        payload = json.dumps({"token": token, "v": AUTH_VERSION}, indent=2).encode()
        handle, temp_name = tempfile.mkstemp(prefix=".auth-", dir=str(directory))
        try:
            # `mkstemp` already made it 0600; keep the fd, write, fsync, rename.
            with os.fdopen(handle, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_name, self.path)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_name)
            raise


def _private_directory(directory: Path) -> None:
    """Owner-only directory, so the file name and the file agree.

    A failure here is an error, not a warning: writing a token into a
    world-readable directory does not provide the storage this promises, and
    continuing would make the promise false.
    """
    if os.name == "nt":
        return
    try:
        directory.chmod(stat.S_IRWXU)
    except OSError as exc:
        raise OSError(
            f"cannot make {directory} owner-only ({exc}); refusing to store the token"
        ) from exc


def _read_no_follow(path: Path) -> str | None:
    """Read the token file without following a symlink at its path.

    Three checks, because no single one is enough:

    - `lstat` before the open refuses a link, a directory, a FIFO or a device
      outright — the type is known without touching the file.
    - `O_NOFOLLOW` refuses a link on POSIX. Windows has no such flag, so the
      open there would follow one. `O_NONBLOCK` is what makes the open itself
      safe: without it, opening a FIFO at this path BLOCKS until a writer
      arrives, and the process hangs before any check can run (found by the
      FIFO test: the read never returned).
    - the opened DESCRIPTOR is checked with `fstat`, and only a regular file is
      read. That is what covers Windows, and what closes the race on POSIX: the
      path could be swapped after the `lstat`.

    The read is capped at `MAX_TOKEN_FILE_BYTES`: the file holds a short JSON
    object, so anything larger is not a token file and must not be buffered.
    """
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        handle = os.open(path, flags)
    except OSError:
        # `ELOOP` from O_NOFOLLOW means the path is a link: refuse it. A
        # missing file lands here too, and is equally "no token".
        return None
    try:
        opened = os.fstat(handle)
        if not stat.S_ISREG(opened.st_mode):
            return None
        if opened.st_size > MAX_TOKEN_FILE_BYTES:
            return None
        with os.fdopen(handle, "rb") as stream:
            handle = -1  # `fdopen` owns it now, and closes it on exit.
            return stream.read(MAX_TOKEN_FILE_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        if handle != -1:
            # Every refusal above returns before `fdopen` takes the descriptor.
            with contextlib.suppress(OSError):
                os.close(handle)
