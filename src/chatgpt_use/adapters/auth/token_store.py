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


class FileTokenStore:
    """One token file: read it, or replace it atomically."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self) -> bool:
        return self.path.exists()

    def read(self) -> str | None:
        try:
            body = self.path.read_text(encoding="utf-8")
        except OSError:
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
    """Owner-only directory, so the file name and the file agree."""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        directory.chmod(stat.S_IRWXU)
