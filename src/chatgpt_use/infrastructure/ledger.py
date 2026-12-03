"""The append-only event ledger at `~/.chatgpt-use/ledger.jsonl`.

`src/ledger.rs` is this module. One JSON line per event, `{v, ts, kind, data}`,
and writing never fails the task it describes: a ledger that cannot be written
warns and gets out of the way.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .receipts import now_secs

__all__ = ["LEDGER_VERSION", "Ledger", "count_recent"]

#: `v` in every line: the line's own shape, not the contract's version.
LEDGER_VERSION = 1

#: How much of the ledger the evidence count reads. The count only needs the
#: calls of the CURRENT run, and a run that made hundreds of calls still fits
#: in a few megabytes — this bounds the read rather than the answer, and a
#: mid-file start simply fails to parse one line, which is skipped.
_EVIDENCE_TAIL = 8 * 1024 * 1024


class Ledger:
    """The audit trail of one state directory."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def record(self, kind: str, data: dict[str, Any]) -> None:
        """Append one event. Best effort: a failure only warns."""
        line = json.dumps(
            {"v": LEDGER_VERSION, "ts": now_secs(), "kind": kind, "data": data},
            ensure_ascii=False,
        )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError as exc:
            print(f"warning: ledger write failed: {exc}", file=sys.stderr)

    def calls_total(self, tool: str | None = None) -> int:
        """How many `tool_call` events the ledger holds, optionally for one tool.

        This is the count `work` takes before a turn and compares after it: the
        difference is the number of calls the TOOL SERVER actually served in
        that turn. A model that writes "$ pytest — 120 passed" without calling
        anything moves this number by zero (review P1).
        """
        total = 0
        for line in self.tail(limit=_EVIDENCE_TAIL).splitlines():
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(event, dict) or event.get("kind") != "tool_call":
                continue
            if tool is not None:
                data = event.get("data")
                if not isinstance(data, dict) or data.get("tool") != tool:
                    continue
            total += 1
        return total

    def tail(self, limit: int = 512 * 1024) -> str:
        """The last `limit` bytes — enough for an hour of events.

        A mid-file start lands inside a line, which simply fails to parse.
        """
        try:
            with self.path.open("rb") as handle:
                handle.seek(0, 2)
                size = handle.tell()
                if size > limit:
                    handle.seek(size - limit)
                return handle.read().decode("utf-8", errors="replace")
        except OSError:
            return ""


def count_recent(lines: list[str], kind: str, now: int, window: int) -> int:
    """Events of `kind` in `lines` no older than `window` before `now`."""
    since = max(0, now - window)
    count = 0
    for line in lines:
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        # The ledger is best-effort telemetry: a line that parses but is not an
        # object — `[]`, `null`, `42` — must be skipped, not raised. This runs
        # right before the browser is opened, so an exception here would stop a
        # turn the telemetry has nothing to say about (PR #48 review, round
        # seven).
        if not isinstance(event, dict):
            continue
        stamp = event.get("ts")
        if event.get("kind") == kind and isinstance(stamp, int) and stamp >= since:
            count += 1
    return count
