"""Named conversation persistence: a local name -> ChatGPT conversation id.

The mapping is one small JSON file per name under `~/.chatgpt-use/conversations/`.
It is written atomically and guarded by a file lock, because two invocations can
race on the same name: the first to create the ChatGPT conversation wins the
mapping, and a later one must reuse it rather than overwrite it.

The name becomes a file name, so it obeys the same conservative alphabet as a
request id (`domain.models.valid_request_id`). This is a local pointer, not a
receipt: losing it loses the convenience name, never a submitted request.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..domain.models import (
    ConversationBusyError,
    ConversationStoreError,
    validate_conversation_id,
    validate_conversation_name,
)
from . import atomic
from .filelock import LockTimeoutError, file_lock
from .paths import Paths

__all__ = [
    "ConversationRecord",
    "ConversationStore",
    "ConversationStoreBusyError",
    "LockedConversation",
    "validate_conversation_name",
]


class ConversationStoreBusyError(ConversationBusyError, ConversationStoreError):
    """Another invocation holds the name lock beyond the allowed wait."""


@dataclass(frozen=True, slots=True)
class ConversationRecord:
    name: str
    conversation_id: str

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "conversation_id": self.conversation_id}


class ConversationStore:
    """The named conversations of one state directory."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths

    def path(self, name: str) -> Path:
        return self.paths.conversation(name)

    @contextmanager
    def locked(self, name: str, *, timeout: float | None = None) -> Generator[LockedConversation]:
        """Hold the name lock for the whole named-request lifecycle.

        All reads and writes of this name inside the block share the same
        critical section, so callers must not nest another file lock for the
        same name.
        """
        validate_conversation_name(name)
        path = self.path(name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConversationStoreError(
                f"could not access the conversation {name}: {exc}"
            ) from exc
        try:
            with file_lock(path, timeout=timeout):
                yield LockedConversation(name=name, path=path)
        except LockTimeoutError as exc:
            raise ConversationStoreBusyError(
                f"conversation {name!r} is busy; another ask with the same "
                "--conversation is running"
            ) from exc

    def load(self, name: str) -> ConversationRecord | None:
        """Read a mapping outside a named-request lifecycle."""
        validate_conversation_name(name)
        path = self.path(name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConversationStoreError(f"could not read the conversation {name}: {exc}") from exc
        try:
            with file_lock(path):
                return _load_locked(path, name)
        except LockTimeoutError as exc:
            raise ConversationStoreBusyError(
                f"conversation {name!r} is busy; another ask with the same "
                "--conversation is running"
            ) from exc


@dataclass(slots=True)
class LockedConversation:
    """One conversation name, accessed under the store's lock."""

    name: str
    path: Path

    def load(self) -> ConversationRecord | None:
        return _load_locked(self.path, self.name)

    def ensure(self, conversation_id: str) -> ConversationRecord:
        """Persist the mapping if it is missing; check the one that is there.

        The read-check-write runs under the caller-held lock, so two invocations
        racing on the same name cannot both claim it. The first persisted id
        wins: a concurrent run that created a different chat must not redirect
        the name at another run mid-flight.

        A name that already points at ANOTHER conversation is a conflict, and
        it is reported: the caller asked for one chat and would be given
        another. The mapping is never overwritten — it belongs to whoever
        wrote it.
        """
        record = ConversationRecord(
            name=self.name, conversation_id=validate_conversation_id(conversation_id)
        )
        existing = self.load()
        if existing is not None:
            if existing.conversation_id != record.conversation_id:
                raise ConversationStoreError(
                    f"conversation {self.name!r} is already bound to "
                    f"{existing.conversation_id}, not {record.conversation_id}; "
                    "the name was not changed"
                )
            # The mapping is there. Its durability is confirmed too: a
            # write whose rename was never synced is not a durable write,
            # and a file that exists is not proof of one. A write that
            # failed after the rename left the file behind, so the retry
            # of such a write ends here -- and it has to sync the
            # directory again to know that the rename is on disk.
            try:
                atomic.fsync_dir(self.path.parent)
            except OSError as exc:
                raise ConversationStoreError(
                    f"could not save the conversation {self.name}: {exc}"
                ) from exc
            return existing
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_atomic(
                self.path, json.dumps(record.to_json(), indent=2, ensure_ascii=False)
            )
            return record
        except OSError as exc:
            raise ConversationStoreError(
                f"could not save the conversation {self.name}: {exc}"
            ) from exc


def _load_locked(path: Path, name: str) -> ConversationRecord | None:
    try:
        body = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConversationStoreError(f"could not read the conversation {name}: {exc}") from exc
    return _parse(body, name)


def _parse(body: str, name: str) -> ConversationRecord | None:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ConversationStoreError(f"conversation {name!r} mapping is corrupted: {exc}") from exc
    if not isinstance(payload, dict):
        raise ConversationStoreError(f"conversation {name!r} mapping is corrupted: expected object")
    named = payload.get("name")
    if not isinstance(named, str) or named != name:
        raise ConversationStoreError(
            f"conversation {name!r} mapping is corrupted: name mismatch {named!r}"
        )
    convo_id = payload.get("conversation_id")
    try:
        cleaned = validate_conversation_id(convo_id)
    except ConversationStoreError as exc:
        raise ConversationStoreError(
            f"conversation {name!r} mapping is corrupted: invalid conversation_id"
        ) from exc
    return ConversationRecord(name=name, conversation_id=cleaned)
