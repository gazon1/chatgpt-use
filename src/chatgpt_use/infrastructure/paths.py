"""Where the tool keeps its state — `contract.json` → `paths`, in one place.

The surface lock deliberately lives outside the state directory: it guards the
shared ChatGPT surface, which other tools in the family lock too.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from ..domain.models import valid_request_id

__all__ = ["Paths"]


@dataclass(frozen=True, slots=True)
class Paths:
    """Every path the tool reads or writes."""

    home: Path

    @classmethod
    def from_environment(cls) -> Paths:
        return cls(home=_home())

    @property
    def state_dir(self) -> Path:
        return self.home / ".chatgpt-use"

    @property
    def requests_dir(self) -> Path:
        return self.state_dir / "requests"

    def receipt(self, request_id: str) -> Path:
        """The receipt of one request. The id becomes a file name, so it has to
        obey `contract.json` → `receipts.id_rules`.

        The name is the id verbatim, exactly as the Rust `receipt::path_for`
        builds it: the contract fixes the path template
        (`requests/<id>.json`), and both implementations have to read the same
        file. Windows reserves some names (`CON`, `NUL`, ...) whatever the
        extension, so such an id fails when the receipt is WRITTEN — a
        platform limit, not a contract one, and it belongs to the receipts
        work (issue #16), not to this path mapping.
        """
        if not valid_request_id(request_id):
            raise ValueError(f"invalid request id: {request_id!r}")
        return self.requests_dir / f"{request_id}.json"

    @property
    def conversations_dir(self) -> Path:
        return self.state_dir / "conversations"

    def conversation(self, name: str) -> Path:
        """The persisted mapping of one named conversation.

        The name becomes a file name, so it has to obey the same conservative
        rules as a request id: a name that could escape the directory, or that
        a platform cannot store, is refused before it touches the filesystem.
        """
        if not valid_request_id(name):
            raise ValueError(f"invalid conversation name: {name!r}")
        return self.conversations_dir / f"{name}.json"

    @property
    def auth_file(self) -> Path:
        return self.state_dir / "auth.json"

    @property
    def projects_file(self) -> Path:
        return self.state_dir / "projects.json"

    @property
    def ledger_file(self) -> Path:
        return self.state_dir / "ledger.jsonl"

    @property
    def throttle_file(self) -> Path:
        return self.state_dir / "throttle.json"

    @property
    def surface_lock(self) -> Path:
        # The Rust binary keeps an explicit HOME first so every tool that shares
        # the lock finds the same file (`src/channel.rs` → `lock_path`).
        home = Path(os.environ["HOME"]) if os.environ.get("HOME") else self.home
        return home / ".chatgpt-web.lock"

    @property
    def update_check_cache(self) -> Path:
        cache = os.environ.get("XDG_CACHE_HOME") or str(self.home / ".cache")
        return Path(cache) / "chatgpt-use" / "update-check.json"


def _home() -> Path:
    """`contract.json` → `paths.home`: the home directory, or the current one."""
    home = _home_env()
    return Path(home) if home else Path.cwd()


def _home_env(windows: bool | None = None) -> str | None:
    """The home directory the contract asks for on this platform.

    Windows resolves `USERPROFILE` and then `HOMEDRIVE`+`HOMEPATH` and ignores
    `HOME`, like the Rust `platform::home_dir`, so both implementations share
    one state directory and one lock.
    """
    if windows is None:
        windows = os.name == "nt"
    if not windows:
        return os.environ.get("HOME") or None
    profile = os.environ.get("USERPROFILE")
    if profile:
        return profile
    homedrive = os.environ.get("HOMEDRIVE")
    homepath = os.environ.get("HOMEPATH")
    return f"{homedrive}{homepath}" if homedrive and homepath else None
