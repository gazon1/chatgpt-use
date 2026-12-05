"""The page's scripts: how to run one, and how to read what it answered.

The page is asked questions as scripts: one JavaScript file per probe,
rendered with the values it takes, run in the tab, and answered with an
object. This module holds the three things every script needs and nobody
should own twice:

- the port that runs a script (`ScriptRunner`), so a UI operation never
  needs the browser itself;
- the readers of an answer (`as_mapping`, `as_bool`, `as_int`,
  `as_text`), so a missing or odd answer is read the same way everywhere;
- the polling helper (`until`, `left`) a UI flow waits with.

It is a leaf: it holds no project logic, opens no browser, and owns no
timer — the deadline of a flow belongs to the flow's caller.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

__all__ = [
    "STEP_WAIT",
    "ScriptRunner",
    "as_bool",
    "as_int",
    "as_mapping",
    "as_text",
    "left",
    "until",
]

#: How long a step of a UI flow waits before it looks again.
STEP_WAIT = 0.5

#: Runs one page script and returns what the page answered.
ScriptRunner = Callable[[str, float], Awaitable[Any]]


async def until(
    deadline: float,
    attempt: Callable[[], Awaitable[dict[str, Any]]],
    done: Callable[[dict[str, Any]], bool],
    *,
    once: bool = False,
) -> dict[str, Any]:
    """Repeat `attempt` until it is `done`, or the deadline passes.

    The last answer is returned either way, so the caller can tell a step
    that worked from one that never did. With `once`, the first attempt
    happens even if the deadline has already passed: a lookup that was
    never asked is not a lookup that found nothing.
    """
    data: dict[str, Any] = {}
    while True:
        if not once and deadline - time.monotonic() <= 0:
            return data
        once = False
        data = await attempt()
        if done(data):
            return data
        if deadline - time.monotonic() <= 0:
            return data
        await asyncio.sleep(STEP_WAIT)


def left(deadline: float, cap: float = 15.0) -> float:
    """The seconds left until `deadline`, capped, and never less than a moment."""
    return max(0.5, min(cap, deadline - time.monotonic()))


def as_mapping(value: Any) -> dict[str, Any] | None:
    """The value as an object, or `None` when it is not one."""
    if isinstance(value, dict):
        return value
    return None


def as_bool(value: Any) -> bool:
    """The value as a flag: only a real `true` is one."""
    return bool(value) if isinstance(value, bool) else False


def as_int(value: Any) -> int:
    """The value as a number: only a real integer is one."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def as_text(value: Any) -> str:
    """The value as text: only a real string is one."""
    return value if isinstance(value, str) else ""
