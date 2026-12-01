"""Account-wide cooldown and request pacing.

`src/throttle.rs` is this module, and the reason it exists is in `AGENTS.md`:
chatgpt.com throttles the ACCOUNT by request count, and a dialog going away
does not mean the cooldown has. A rate-limit hit therefore writes
`throttle.json` with an `until` time, and every later run refuses before it
touches the browser — because a page load is about 45 requests, which is
exactly the traffic that keeps the account throttled.

The decisions (`after_hit`, `remaining`, `pace_warning`) are pure functions
over plain values; the file is the only state.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from .filelock import file_lock
from .ledger import count_recent
from .receipts import now_secs

__all__ = [
    "COOLDOWNS",
    "EVENT_PAGE_LOAD",
    "EVENT_SEND",
    "Cooldown",
    "Throttle",
    "after_hit",
    "human",
    "pace_warning",
    "remaining",
]

#: Cooldown after the first hit, then after repeats within `REPEAT_WINDOW`.
COOLDOWNS: tuple[int, ...] = (5 * 60, 15 * 60, 30 * 60)

#: Hits further apart than this start the escalation over.
REPEAT_WINDOW = 60 * 60

#: Page loads per hour before warning. About 23 full loads in one afternoon
#: tripped the throttle on the account this was built against.
DEFAULT_WARN_LOADS = 15

#: Submitted prompts per hour before warning.
DEFAULT_WARN_SENDS = 40

PACE_WINDOW = 60 * 60

EVENT_PAGE_LOAD = "page_load"
EVENT_SEND = "send"

#: Setting this to anything but an empty string or `0` skips the check.
IGNORE_FLAG = "CHATGPT_USE_IGNORE_COOLDOWN"


@dataclass(frozen=True, slots=True)
class Cooldown:
    """When new runs may open the browser again, and how often this happened."""

    until: int = 0
    last_hit: int = 0
    hits: int = 0

    def to_json(self) -> dict[str, int]:
        return {"until": self.until, "last_hit": self.last_hit, "hits": self.hits}


def after_hit(previous: Cooldown | None, now: int) -> Cooldown:
    """The cooldown after a hit at `now`, given the one on record.

    Repeat hits within an hour escalate through `COOLDOWNS` and cap there. A
    cooldown already running is never shortened.
    """
    if previous is not None and now - previous.last_hit < REPEAT_WINDOW:
        hits = previous.hits + 1
    else:
        hits = 1
    step = COOLDOWNS[min(hits - 1, len(COOLDOWNS) - 1)]
    until = max(now + step, previous.until if previous else 0)
    return Cooldown(until=until, last_hit=now, hits=hits)


def remaining(state: Cooldown | None, now: int) -> int | None:
    """Seconds of cooldown left at `now`, or `None` when there is none."""
    if state is None:
        return None
    left = state.until - now
    return left if left > 0 else None


def human(secs: int) -> str:
    """A duration the way the refusal message says it."""
    return f"{(secs + 59) // 60} min" if secs >= 60 else f"{secs}s"


def pace_warning(kind: str, count: int, limit: int) -> str | None:
    """The warning due at `count` events of `kind`, or `None`.

    It only warns: ChatGPT publishes no quota to enforce, and a limit of 0
    disables it.
    """
    if limit == 0 or count < limit:
        return None
    what = "ChatGPT page loads" if kind == EVENT_PAGE_LOAD else "prompts sent"
    return (
        f"warning: {count} {what} in the last hour on this machine — near the pace that has "
        "tripped chatgpt.com's 'Too many requests' throttle before. Consider pausing."
    )


class Throttle:
    """The account's cooldown file, and the pace warnings around it."""

    def __init__(self, path: Path, ledger_path: Path) -> None:
        self.path = path
        self.ledger_path = ledger_path

    # -- the cooldown ----------------------------------------------------

    def load(self) -> Cooldown | None:
        """The recorded cooldown, or `None` when there is none to honour.

        An unreadable file is `None` here, and `read()` is what tells the two
        apart: `load` is for recording a new hit, which may overwrite a
        damaged file; refusing runs is `refuse_message`'s job.
        """
        state, _unreadable = self.read()
        return state

    def read(self) -> tuple[Cooldown | None, bool]:
        """The cooldown, and whether a file exists that is not a readable one.

        A damaged `throttle.json` is not "no cooldown": the account may well
        still be cooling down, and opening the browser (about 45 requests) is
        exactly what deepens a throttle. So the caller is told, and refuses
        (PR #48 review, finding 4).
        """
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None, False
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return None, True
        if not isinstance(payload, dict):
            return None, True
        try:
            return (
                Cooldown(
                    until=_count("until", payload),
                    last_hit=_count("last_hit", payload),
                    hits=_count("hits", payload),
                ),
                False,
            )
        except (TypeError, ValueError):
            return None, True

    def left(self, now: int) -> int | None:
        """Seconds of cooldown left, or `None` when clear or overridden."""
        if _env_flag(IGNORE_FLAG):
            return None
        state, unreadable = self.read()
        if unreadable:
            # Not "clear": unknown. The caller refuses on `unreadable`.
            return None
        return remaining(state, now)

    def note_hit(self, now: int) -> Cooldown:
        """Record a rate-limit hit. Best effort: a write error only warns.

        The read, the escalation and the write are one critical section: two
        runs throttled at the same moment would otherwise both read the same
        previous state, both compute `hits=1`, and the escalation the cooldown
        depends on would be lost.
        """
        try:
            with file_lock(self.path):
                state = after_hit(self.load(), now)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(f".json.{os.getpid()}")
                tmp.write_text(json.dumps(state.to_json()), encoding="utf-8")
                os.replace(tmp, self.path)
        except OSError as exc:
            print(f"warning: could not record the rate-limit cooldown: {exc}", file=sys.stderr)
            return after_hit(self.load(), now)
        print(
            f"rate-limited: pausing new ChatGPT runs for {human(state.until - state.last_hit)} "
            f"(hit {state.hits} within the hour)",
            file=sys.stderr,
        )
        return state

    # -- the port the channel drives --------------------------------------

    def refuse_message(self) -> str | None:
        """The refusal a run in cooldown gets, or `None` to go ahead."""
        if _env_flag(IGNORE_FLAG):
            return None
        state, unreadable = self.read()
        if unreadable:
            return (
                f"{self.path} is unreadable, so this machine cannot tell whether the "
                "account is still cooling down from a throttle. Not opening the browser "
                "(a page load is ~45 requests, which is what deepens a throttle). "
                f"Delete the file to clear the cooldown, or set {IGNORE_FLAG}=1 to go anyway."
            )
        left = remaining(state, now_secs())
        if left is None:
            return None
        return (
            "chatgpt.com rate-limited this account recently; new runs are paused for "
            f"{human(left)} more so the cooldown can clear (every retry costs more "
            "requests and extends it). Set CHATGPT_USE_IGNORE_COOLDOWN=1 to go anyway."
        )

    def page_load(self) -> None:
        """Take the lock's page load as a pacing event."""
        self.note_event(EVENT_PAGE_LOAD, {}, now_secs())

    def sent(self) -> None:
        """Take the submitted prompt as a pacing event."""
        self.note_event(EVENT_SEND, {}, now_secs())

    def rate_limited(self) -> None:
        """A throttle hit starts or extends the cooldown."""
        self.note_hit(now_secs())

    # -- the pace --------------------------------------------------------

    def note_event(self, kind: str, data: dict[str, object], now: int) -> None:
        """Warn first if the last hour is already busy, then record the event."""
        default = DEFAULT_WARN_LOADS if kind == EVENT_PAGE_LOAD else DEFAULT_WARN_SENDS
        name = (
            "CHATGPT_USE_WARN_LOADS_PER_HOUR"
            if kind == EVENT_PAGE_LOAD
            else "CHATGPT_USE_WARN_SENDS_PER_HOUR"
        )
        limit = _env_int(name, default)
        count = count_recent(self._lines(), kind, now, PACE_WINDOW)
        warning = pace_warning(kind, count + 1, limit)
        if warning is not None:
            print(warning, file=sys.stderr)
        self._append(kind, data)

    def _lines(self) -> list[str]:
        from .ledger import Ledger

        return Ledger(self.ledger_path).tail().splitlines()

    def _append(self, kind: str, data: dict[str, object]) -> None:
        from .ledger import Ledger

        Ledger(self.ledger_path).record(kind, data)


def _count(key: str, payload: dict[str, object]) -> int:
    """A non-negative integer field of the cooldown file.

    An absent key is 0 — a file written before this field existed is still a
    cooldown. A key that is present with the wrong value is damage, and raises,
    so `read` can report the file as unreadable rather than as "no cooldown".
    """
    if key not in payload:
        return 0
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, int):
        # These are Unix seconds and counts. A float, a string or a nested
        # object is a damaged file, not a value to coerce: `1234.9` is not the
        # timestamp anyone meant (PR #48 review, round seven).
        raise TypeError(f"{key} is not an integer: {value!r}")
    if value < 0:
        raise ValueError(f"{key} is negative: {value}")
    return value


def _env_flag(name: str) -> bool:
    value = os.environ.get(name, "")
    return bool(value) and value != "0"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, ""))
    except ValueError:
        return default
