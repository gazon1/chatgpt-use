"""The creations of projects that were never confirmed: `projects.json`.

A run that presses the Create control of the new-project dialog may never
learn whether the project was made: the list of projects may not have
rendered yet, and the run may end before it does. A run that cannot tell
must not create a second project with the same name -- so it leaves a note
behind, and the next run reconciles the note instead of creating again.

The note is small: the exact name of the project and the time of the
operation. It is written atomically and guarded by the file lock the other
durable state uses, so two runs cannot write it at the same time and lose
one of the notes.

This is not a workflow. There is no state machine and no scheduler here:
the note says one thing -- a creation of this name may have happened -- and
the run that reads it decides what to do about it.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..domain.models import ProjectStateError
from . import atomic
from .filelock import LockTimeoutError, file_lock
from .paths import Paths

__all__ = ["PendingProject", "ProjectState"]

#: How long a run waits for the note's lock. The note is small and it is
#: held for a moment, so a lock that cannot be taken is a state that
#: cannot be trusted -- not a reason to wait for ever.
LOCK_TIMEOUT = 5.0


@dataclass(frozen=True, slots=True)
class PendingProject:
    """A creation of a project whose outcome was never established."""

    name: str
    at: float

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "at": self.at}


class ProjectState:
    """The creations of projects this tool could not confirm.

    Without a state directory the notes live in the process only: a run
    that could not confirm a creation still refuses to create the same
    name again, but only as long as it lives. The composition root always
    wires the file, so the note outlives the run that left it.
    """

    def __init__(self, paths: Paths | None = None) -> None:
        self._paths = paths
        self._memory: dict[str, PendingProject] = {}

    @property
    def path(self) -> Path | None:
        """The file the notes live in, when they live in a file at all."""
        return self._paths.projects_file if self._paths else None

    def pending(self, name: str) -> PendingProject | None:
        """The creation of `name` that was never confirmed, if there is one."""
        path = self.path
        if path is None:
            return self._memory.get(name)
        entry = self._read(path).get(name)
        if not isinstance(entry, dict):
            return None
        at = entry.get("at")
        return PendingProject(name=name, at=float(at) if isinstance(at, (int, float)) else 0.0)

    def mark(self, name: str, at: float | None = None) -> None:
        """Remember that a creation of `name` may have happened."""
        when = time.time() if at is None else at
        path = self.path
        if path is None:
            self._memory[name] = PendingProject(name=name, at=when)
            return
        try:
            with file_lock(path, timeout=LOCK_TIMEOUT):
                notes = self._read(path)
                notes[name] = PendingProject(name=name, at=when).to_json()
                self._write(path, notes)
        except LockTimeoutError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc

    def clear(self, name: str) -> None:
        """Forget the creation of `name`: it was seen, or it never happened."""
        path = self.path
        if path is None:
            self._memory.pop(name, None)
            return
        try:
            with file_lock(path, timeout=LOCK_TIMEOUT):
                notes = self._read(path)
                if name not in notes:
                    return
                del notes[name]
                self._write(path, notes)
        except LockTimeoutError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc

    def _read(self, path: Path) -> dict[str, Any]:
        """The notes of the file, or none of them."""
        try:
            body = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ProjectStateError(f"could not read the pending projects: {exc}") from exc
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProjectStateError(f"the pending projects are corrupted: {exc}") from exc
        if not isinstance(payload, dict):
            raise ProjectStateError("the pending projects are corrupted: expected an object")
        notes = payload.get("pending")
        if not isinstance(notes, dict):
            raise ProjectStateError("the pending projects are corrupted: expected a mapping")
        return notes

    def _write(self, path: Path, notes: dict[str, Any]) -> None:
        """Write the notes, so a reader sees the old file or the new one."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic.write_atomic(path, json.dumps({"pending": notes}, indent=2, ensure_ascii=False))
        except OSError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc
