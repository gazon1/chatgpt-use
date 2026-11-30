"""Where the tool keeps its state — `contract.json` → `paths`, in one place.

The surface lock deliberately lives outside the state directory: it guards the
shared ChatGPT surface, which other tools in the family lock too.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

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
        return self.requests_dir / f"{request_id}.json"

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
        return self.home / ".chatgpt-web.lock"

    @property
    def update_check_cache(self) -> Path:
        cache = os.environ.get("XDG_CACHE_HOME") or str(self.home / ".cache")
        return Path(cache) / "chatgpt-use" / "update-check.json"


def _home() -> Path:
    """`contract.json` → `paths.home`: the home directory, or the current one."""
    home = os.environ.get("HOME")
    if not home:
        home = os.environ.get("USERPROFILE")
    if not home:
        homedrive = os.environ.get("HOMEDRIVE")
        homepath = os.environ.get("HOMEPATH")
        home = f"{homedrive}{homepath}" if homedrive and homepath else None
    return Path(home) if home else Path.cwd()
