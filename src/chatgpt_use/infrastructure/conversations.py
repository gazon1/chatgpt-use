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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..domain.models import ReceiptWriteError, valid_request_id
from .atomic import write_atomic
from .filelock import file_lock
from .paths import Paths

__all__ = ["ConversationRecord", "ConversationStore", "validate_conversation_name"]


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


class ConversationStore:
    """The named conversations of one state directory."""

    def __init__(self, paths: Paths) -> None:
        self.paths = paths

    def path(self, name: str) -> Path:
        return self.paths.conversation(name)

    def load(self, name: str) -> ConversationRecord | None:
        validate_conversation_name(name)
        path = self.path(name)
        try:
            body = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ReceiptWriteError(f"could not read the conversation {name}: {exc}") from exc
        return _parse(body, name)

    def ensure(self, name: str, conversation_id: str) -> ConversationRecord:
        """Persist the mapping if it is missing; keep the existing one if present.

        The read-check-write runs under the conversation's lock, so two
        invocations racing on the same name cannot both claim it. The first
        persisted id wins: a concurrent run that created a different chat must
        not redirect the name at another run mid-flight.
        """
        validate_conversation_name(name)
        record = ConversationRecord(name=name, conversation_id=conversation_id)
        path = self.path(name)
        try:
            with file_lock(path):
                existing = self._load_locked(name)
                if existing is not None:
                    return existing
                path.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(path, json.dumps(record.to_json(), indent=2, ensure_ascii=False))
                return record
        except OSError as exc:
            raise ReceiptWriteError(f"could not save the conversation {name}: {exc}") from exc

    def record(self, name: str, conversation_id: str) -> ConversationRecord:
        """Record the id for a name that is known to be free.

        Unlike `ensure`, this is used only when the caller has just created the
        conversation for this name and holds the shared surface lock, so no
        other run can be creating the same named conversation in parallel.
        It still refuses to overwrite a different, existing mapping.
        """
        validate_conversation_name(name)
        record = ConversationRecord(name=name, conversation_id=conversation_id)
        path = self.path(name)
        try:
            with file_lock(path):
                existing = self._load_locked(name)
                if existing is not None:
                    if existing.conversation_id == conversation_id:
                        return existing
                    return existing
                path.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(path, json.dumps(record.to_json(), indent=2, ensure_ascii=False))
                return record
        except OSError as exc:
            raise ReceiptWriteError(f"could not save the conversation {name}: {exc}") from exc

    def _load_locked(self, name: str) -> ConversationRecord | None:
        path = self.path(name)
        try:
            body = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return _parse(body, name)


def _parse(body: str, name: str) -> ConversationRecord | None:
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    named = payload.get("name")
    if named is not None and str(named) != name:
        return None
    convo_id = payload.get("conversation_id")
    if not isinstance(convo_id, str) or not convo_id.strip():
        return None
    return ConversationRecord(name=name, conversation_id=convo_id.strip())
