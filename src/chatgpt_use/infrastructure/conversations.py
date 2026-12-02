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
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..domain.models import ReceiptWriteError, valid_request_id
from .atomic import write_atomic
from .filelock import LockTimeoutError, file_lock
from .paths import Paths

__all__ = [
    "ConversationRecord",
    "ConversationStore",
    "LockedConversation",
    "validate_conversation_name",
]

_WINDOWS_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


@dataclass(frozen=True, slots=True)
class ConversationRecord:
    name: str
    conversation_id: str

    def to_json(self) -> dict[str, Any]:
        return {"name": self.name, "conversation_id": self.conversation_id}


def validate_conversation_name(name: str) -> None:
    if not valid_request_id(name):
        raise ValueError(
            f"invalid conversation name {name!r}: use letters, digits, '.', '_' or '-' (up to 128)"
        )
    if name.upper() in _WINDOWS_RESERVED:
        raise ValueError(
            f"invalid conversation name {name!r}: reserved file name on Windows"
        )


class ConversationStore:
    """The named conversations of one state directory."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths

    def path(self, name: str) -> Path:
        return self.paths.conversation(name)

    @contextmanager
    def locked(
        self, name: str, *, timeout: float | None = 60.0
    ) -> Iterator["LockedConversation"]:
        """Hold the name lock for the whole named-request lifecycle.

        All reads and writes of this name inside the block share the same
        critical section, so callers must not nest another file lock for the
        same name.
        """
        validate_conversation_name(name)
        path = self.path(name)
        try:
            with file_lock(path, timeout=timeout):
                yield LockedConversation(name=name, path=path)
        except LockTimeoutError:
            raise
        except OSError as exc:
            raise ReceiptWriteError(f"could not access the conversation {name}: {exc}") from exc

    def load(self, name: str) -> ConversationRecord | None:
        """Read a mapping outside a named-request lifecycle."""
        validate_conversation_name(name)
        path = self.path(name)
        try:
            with file_lock(path):
                return _load_locked(path, name)
        except OSError as exc:
            raise ReceiptWriteError(f"could not read the conversation {name}: {exc}") from exc


@dataclass(slots=True)
class LockedConversation:
    """One conversation name, accessed under the store's lock."""

    name: str
    path: Path

    def load(self) -> ConversationRecord | None:
        return _load_locked(self.path, self.name)

    def ensure(self, conversation_id: str) -> ConversationRecord:
        """Persist the mapping if it is missing; keep the existing one if present.

        The read-check-write runs under the caller-held lock, so two invocations
        racing on the same name cannot both claim it. The first persisted id
        wins: a concurrent run that created a different chat must not redirect
        the name at another run mid-flight.
        """
        record = ConversationRecord(name=self.name, conversation_id=_clean_id(conversation_id))
        existing = self.load()
        if existing is not None:
            return existing
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(self.path, json.dumps(record.to_json(), indent=2, ensure_ascii=False))
            return record
        except OSError as exc:
            raise ReceiptWriteError(f"could not save the conversation {self.name}: {exc}") from exc


def _clean_id(conversation_id: str) -> str:
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise ReceiptWriteError("conversation id must be a non-empty string")
    return conversation_id.strip()


def _load_locked(path: Path, name: str) -> ConversationRecord | None:
    try:
        body = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ReceiptWriteError(f"could not read the conversation {name}: {exc}") from exc
    return _parse(body, name)


def _parse(body: str, name: str) -> ConversationRecord | None:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, ValueError) as exc:
        raise ReceiptWriteError(f"conversation {name!r} mapping is corrupted: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReceiptWriteError(f"conversation {name!r} mapping is corrupted: expected object")
    named = payload.get("name")
    if named is not None and str(named) != name:
        raise ReceiptWriteError(
            f"conversation {name!r} mapping is corrupted: name mismatch {named!r}"
        )
    convo_id = payload.get("conversation_id")
    if not isinstance(convo_id, str) or not convo_id.strip():
        raise ReceiptWriteError(
            f"conversation {name!r} mapping is corrupted: missing conversation_id"
        )
    return ConversationRecord(name=name, conversation_id=convo_id.strip())
