"""The creations of projects this tool could not confirm: `projects.json`.

The file holds two mappings, and both are about the NAME of a project.

`pending` holds the CLAIMS: the right to create a project of that name
was taken by a run, and the outcome of that creation was never
established. A run that takes the claim presses the Create control; a run
that finds the claim does not press it, and says that it cannot tell.
Every claim carries a TOKEN: the run that took it may give it back, and
no other run may take it away from it.

`created` holds the CREATIONS that were confirmed: the run pressed the
Create control and the page SHOWED the project afterwards, and this is its
id. The entry is not dropped because ONE page showed the project: the list
of projects may show what it showed before the creation, and a run whose
list is behind must not make a second one of that name. The entry goes
only when somebody reconciles the name on purpose.

The claim is taken BEFORE the create control is handed to the browser, so
two runs cannot both press it: the check and the write happen together
under the file lock, and the first one wins. It is given back -- BY THE RUN
THAT TOOK IT, and only with its token -- when it is established that
nothing was pressed. When the page shows the project, the claim does not
go: it becomes the confirmed creation, which holds the name just as well
and says more. It is NOT given back because it is old: an unknown outcome
does not become safe to repeat because time passed.

An entry that is not what it claims to be -- not an object, a name that is
not the name of its key, a time that is not a time -- is a state this tool
cannot trust, and it is reported as such: the run says that it cannot tell,
and creates nothing.

This is not a workflow. There is no state machine and no scheduler here:
an entry says one thing -- a creation of this name may have happened, or
did happen -- and the run that reads it decides what to do about it.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..domain.models import ProjectStateError
from . import atomic
from .filelock import LockTimeoutError, file_lock
from .paths import Paths

__all__ = ["CreatedProject", "PendingProject", "ProjectNote", "ProjectState"]

#: How long a run waits for the note's lock. The note is small and it is
#: held for a moment, so a lock that cannot be taken is a state that
#: cannot be trusted -- not a reason to wait for ever.
LOCK_TIMEOUT = 5.0


@dataclass(frozen=True, slots=True)
class PendingProject:
    """A claim on the right to create a project of that name.

    The token says WHICH run took the claim. Only that run may give it
    back: a claim of another run is that run's right, and nobody else may
    take it away from it.
    """

    name: str
    at: float
    token: str

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "at": self.at, "token": self.token}


@dataclass(frozen=True, slots=True)
class CreatedProject:
    """A creation that the page confirmed, with the id of the project."""

    name: str
    at: float
    project_id: str

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "at": self.at, "id": self.project_id}


@dataclass(frozen=True, slots=True)
class _Notes:
    """What the file holds: the claims and the confirmed creations."""

    pending: dict[str, Any]
    created: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ProjectNote:
    """What the file says about one name: a claim, a creation, or both.

    The two are read together, under one lock: a run that read the claim
    and the creation in two goes could see a world that never was.
    """

    pending: PendingProject | None = None
    created: CreatedProject | None = None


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
        self._created: dict[str, CreatedProject] = {}

    @property
    def path(self) -> Path | None:
        """The file the notes live in, when they live in a file at all."""
        return self._paths.projects_file if self._paths else None

    def pending(self, name: str) -> PendingProject | None:
        """The claim on the name `name`, if there is one.

        A state that cannot be read is not a state that says nothing
        happened: an entry that is not what it claims to be is a state
        this tool cannot trust, and it is reported as such.
        """
        path = self.path
        if path is None:
            return self._memory.get(name)
        return self.lookup_state(name).pending

    def created(self, name: str) -> CreatedProject | None:
        """The creation of `name` that the page confirmed, if there is one.

        The project exists -- the page showed it -- and this is its id.
        The entry stays until a run looks the project up and finds it: the
        list may show what it showed before the creation, and a run that
        cannot see the project must not make a second one of that name.
        """
        path = self.path
        if path is None:
            return self._created.get(name)
        return self.lookup_state(name).created

    def lookup_state(self, name: str) -> ProjectNote:
        """What the file says about the name `name`, read in one go.

        The claim and the creation are read together: a run that read them
        in two goes could see a world that never was -- a claim that was
        given back and a creation that was not written yet, or the other
        way round.
        """
        path = self.path
        if path is None:
            return ProjectNote(pending=self._memory.get(name), created=self._created.get(name))
        notes = self._read(path)
        entry = notes.pending.get(name)
        pending = None if entry is None else self._claim_entry(name, entry)
        entry = notes.created.get(name)
        created = None if entry is None else self._created_entry(name, entry)
        return ProjectNote(pending=pending, created=created)

    def claim(self, name: str, at: float | None = None) -> str | None:
        """Take the right to create the project called `name`.

        The check and the write happen together under the lock, so two runs
        cannot both take the right: the first one wins, and the second one
        is told that somebody else holds it. The answer is the TOKEN of the
        claim -- or nothing at all. The token is what this run has to show
        to give the claim back, and the token of another run gives nothing
        away.

        A name that was CREATED holds the right too -- nobody may make a
        second project of a name the page already showed.

        A state that cannot be read or written is not a state that says
        nothing happened: it is a state this tool cannot trust, and it is
        reported as such.
        """
        when = time.time() if at is None else at
        token = uuid.uuid4().hex
        path = self.path
        if path is None:
            if name in self._memory or name in self._created:
                return None
            self._memory[name] = PendingProject(name=name, at=when, token=token)
            return token
        try:
            with file_lock(path, timeout=LOCK_TIMEOUT):
                notes = self._read(path)
                if name in notes.pending or name in notes.created:
                    return None
                notes.pending[name] = PendingProject(name=name, at=when, token=token).to_json()
                self._write(path, notes)
        except LockTimeoutError as exc:
            raise ProjectStateError(f"could not claim the pending projects: {exc}") from exc
        return token

    def confirm(self, name: str, project_id: str, at: float | None = None) -> None:
        """Record the creation of `name`: the page SHOWED the project.

        The page showed the project, so the project exists -- and the id
        is known. The claim goes and the creation comes, in ONE write: a
        run that finds neither would take the right and create a second
        project of a name the page already showed.

        Any run may confirm: the claim it replaces may be the claim of
        another run -- that run pressed the create control and the page
        showed the result, so the name is settled for everybody. The
        creation that is written down already stays as it is: one page
        that shows the project does not prove that another page's list has
        caught up, and a run whose list is behind must not make a second
        project of that name.
        """
        when = time.time() if at is None else at
        path = self.path
        if path is None:
            self._memory.pop(name, None)
            self._created.setdefault(
                name, CreatedProject(name=name, at=when, project_id=project_id)
            )
            return
        try:
            with file_lock(path, timeout=LOCK_TIMEOUT):
                notes = self._read(path)
                if name not in notes.pending and name in notes.created:
                    # Nothing to settle, and the creation that is written
                    # down is not this run's to rewrite.
                    return
                notes.pending.pop(name, None)
                notes.created.setdefault(
                    name,
                    CreatedProject(name=name, at=when, project_id=project_id).to_json(),
                )
                self._write(path, notes)
        except LockTimeoutError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc

    def release(self, name: str, token: str) -> bool:
        """Give the claim on the name back: nothing was pressed.

        Only the run that took the claim gives it back: a claim of another
        run is that run's right, and nobody else may take it away from it.
        The token says that this run is that run. A token that does not
        match the claim in the file takes nothing away -- an old token must
        not be able to drop the claim of a newer run.

        The answer is whether the claim was given back.
        """
        path = self.path
        if path is None:
            entry = self._memory.get(name)
            if entry is None or entry.token != token:
                return False
            del self._memory[name]
            return True
        try:
            with file_lock(path, timeout=LOCK_TIMEOUT):
                notes = self._read(path)
                entry = notes.pending.get(name)
                if entry is None:
                    return False
                if self._claim_entry(name, entry).token != token:
                    return False
                del notes.pending[name]
                self._write(path, notes)
        except LockTimeoutError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc
        return True

    def forget(self, name: str) -> None:
        """Forget the creation of the name, on purpose.

        This is the RECONCILIATION, and it is never done because one page
        showed the project: a list of projects that shows what it showed
        before the creation is not a proof that the project is gone. A run
        that wants the name back has to say that the project is gone --
        the page does not say that by itself.
        """
        path = self.path
        if path is None:
            self._created.pop(name, None)
            return
        try:
            with file_lock(path, timeout=LOCK_TIMEOUT):
                notes = self._read(path)
                if name not in notes.created:
                    return
                del notes.created[name]
                self._write(path, notes)
        except LockTimeoutError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc

    def _read(self, path: Path) -> _Notes:
        """The notes of the file, or none of them.

        Every entry is checked: an entry that does not say what it claims
        to say is not an entry that says nothing happened, and the file is
        reported as corrupted rather than read as empty.
        """
        try:
            body = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _Notes(pending={}, created={})
        except OSError as exc:
            raise ProjectStateError(f"could not read the pending projects: {exc}") from exc
        try:
            payload = json.loads(body)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ProjectStateError(f"the pending projects are corrupted: {exc}") from exc
        if not isinstance(payload, dict):
            raise ProjectStateError("the pending projects are corrupted: expected an object")
        pending = payload.get("pending")
        if not isinstance(pending, dict):
            raise ProjectStateError("the pending projects are corrupted: expected a mapping")
        created = payload.get("created", {})
        if not isinstance(created, dict):
            raise ProjectStateError("the pending projects are corrupted: expected a mapping")
        for key, entry in pending.items():
            self._claim_entry(key, entry)
        for key, entry in created.items():
            self._created_entry(key, entry)
        return _Notes(pending=pending, created=created)

    def _claim_entry(self, name: str, entry: Any) -> PendingProject:
        """One claim of the file, when it says what it claims to say."""
        fields = self._fields(name, entry)
        token = fields.get("token")
        if not isinstance(token, str) or not token:
            raise ProjectStateError(
                f"the pending projects are corrupted: the claim of {name!r} has no token"
            )
        return PendingProject(name=name, at=float(fields["at"]), token=token)

    def _created_entry(self, name: str, entry: Any) -> CreatedProject:
        """One creation of the file, when it says what it claims to say."""
        fields = self._fields(name, entry)
        project_id = fields.get("id")
        if not isinstance(project_id, str) or not project_id:
            raise ProjectStateError(
                f"the pending projects are corrupted: the creation of {name!r} has no id"
            )
        return CreatedProject(name=name, at=float(fields["at"]), project_id=project_id)

    def _fields(self, name: str, entry: Any) -> dict[str, Any]:
        """The fields of one entry, when they say what they claim to say.

        The time of a run is a moment the tool can put in words: a value
        that is not a number, that is not finite, or that no calendar
        could hold, is not a time -- and an entry that does not say what it
        claims to say is a state this tool cannot trust.
        """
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
        if not math.isfinite(float(at)):
            raise ProjectStateError(
                f"the pending projects are corrupted: the entry of {name!r} has no finite time"
            )
        try:
            datetime.fromtimestamp(float(at), tz=UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise ProjectStateError(
                f"the pending projects are corrupted: the entry of {name!r} has no usable time"
            ) from exc
        return entry

    def _write(self, path: Path, notes: _Notes) -> None:
        """Write the notes, so a reader sees the old file or the new one."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic.write_atomic(
                path,
                json.dumps(
                    {"pending": notes.pending, "created": notes.created},
                    indent=2,
                    ensure_ascii=False,
                ),
            )
        except OSError as exc:
            raise ProjectStateError(f"could not save the pending projects: {exc}") from exc
