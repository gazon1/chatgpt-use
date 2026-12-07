"""The creations of projects that were never confirmed: `projects.json`.

The entry of a name is a CLAIM: the right to create the project of that
name was taken by a run, and the outcome of that creation was never
established. A run that takes the claim presses the Create control; a run
that finds the claim does not press it, and says that it cannot tell.

The claim is taken BEFORE the create control is handed to the browser, so
two runs cannot both press it: the check and the write happen together
under the file lock, and the first one wins. It is given back when the
page shows the project, or when it is established that nothing was pressed.
It is NOT given back because it is old: an unknown outcome does not become
safe to repeat because time passed.

The entry is small: the exact name of the project and the time of the
operation. It is written atomically and guarded by the file lock the other
durable state uses, so two runs cannot write it at the same time and lose
one of the entries.

This is not a workflow. There is no state machine and no scheduler here:
the entry says one thing -- a creation of this name may have happened --
and the run that reads it decides what to do about it.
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
        """The creation of `name` that was never confirmed, if there is one.

        A state that cannot be read is not a state that says nothing
        happened: an entry that is not what it claims to be is a state
        this tool cannot trust, and it is reported as such.
        """
        path = self.path
        if path is None:
            return self._memory.get(name)
        entry = self._read(path).get(name)
        if entry is None:
            return None
        return self._entry(name, entry)

    def claim(self, name: str, at: float | None = None) -> bool:
        """Take the right to create the project called `name`.

        The check and the write happen together under the lock, so two runs
        cannot both take the right: the first one wins, and the second one
        is told that somebody else holds it. The answer is whether this
        run took it.

        A state that cannot be read or written is not a state that says
        nothing happened: it is a state this tool cannot trust, and it is
        reported as such.
        """
        when = time.time() if at is None else at
        path = self.path
        if path is None:
            if name in self._memory:
                return False
            self._memory[name] = PendingProject(name=name, at=when)
            return True
        try:
            with file_lock(path, timeout=LOCK_TIMEOUT):
                notes = self._read(path)
                if name in notes:
                    return False
                notes[name] = PendingProject(name=name, at=when).to_json()
                self._write(path, notes)
        except LockTimeoutError as exc:
            raise ProjectStateError(f"could not claim the pending projects: {exc}") from exc
        return True

    def clear(self, name: str) -> None:
        """Give the claim of `name` back: it was seen, or nothing happened."""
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
        """The notes of the file, or none of them.

        Every entry is checked: an entry that does not say what it claims
        to say is not an entry that says nothing happened, and the file is
        reported as corrupted rather than read as empty.
        """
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
        for key, entry in notes.items():
            self._entry(key, entry)
        return notes

    def _entry(self, name: str, entry: Any) -> PendingProject:
        """One entry of the file, when it says what it claims to say."""
        if not isinstance(entry, dict):
            raise ProjectStateError(
                f"the pending projects are corrupted: the entry of {name!r} is not an object"
            )
        said = entry.get("name")
        if not isinstance(said, str) or said != name:
            raise ProjectStateError(
                f"the pending projects are corrupted: the entry of {name!r} names {said!r}"
            )
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            raise ProjectStateError(
                f"the pending projects are corrupted: the entry of {name!r} has no time"
            )
        return PendingProject(name=name, at=float(at))

    def _write(self, path: Path, notes: dict[str, Any]) -> None:
        """Write the notes, so a reader sees the old file or the new one."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic.write_atomic(path, json.dumps({"pending": notes}, indent=2, ensure_ascii=False))
        except OSError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc
