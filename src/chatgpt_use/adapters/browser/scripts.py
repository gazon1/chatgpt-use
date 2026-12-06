"""The page's scripts: how to run one, and how to read what it answered.

The page is asked questions as scripts: one JavaScript file per probe,
rendered with the values it takes, run in the tab, and answered with an
object. This module holds the three things every script needs and nobody
should own twice:

- the port that runs a script (`ScriptRunner`), so a UI operation never
  needs the browser itself;
- the readers of an answer (`as_mapping`, `as_bool`, `as_int`,
  `as_text`), so a missing or odd answer is read the same way everywhere;
- the polling helpers (`until_read`, `step_once`, `left`) a UI flow
  waits with: one for reading the page, one for changing it.

It is a leaf: it holds no project logic, opens no browser, and owns no
timer — the deadline of a flow belongs to the flow's caller.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

__all__ = [
    "MIN_BUDGET",
    "READ_TIMEOUT",
    "STEP_WAIT",
    "BrowserAction",
    "ScriptRunner",
    "as_bool",
    "as_int",
    "as_mapping",
    "as_text",
    "left",
    "read_budget",
    "step_once",
    "until_read",
]

#: The shortest budget that is still a budget.
#:
#: A browser process cannot be asked to do something in less than this:
#: the adapter raises every smaller budget to it, so a caller that has
#: 20 milliseconds left and asks for 20 milliseconds gets 100. A change
#: that is started below this floor therefore runs PAST the deadline it
#: was given, and a change is never started below it.
MIN_BUDGET = 0.1

#: How long a step of a UI flow waits before it looks again.
STEP_WAIT = 0.5

#: The moment a read-only observation gets when the deadline has passed.
READ_TIMEOUT = 1.0

#: Runs one page script and returns what the page answered.
ScriptRunner = Callable[[str, float], Awaitable[Any]]

#: Presses the control a page chose, through the browser.
#:
#: The page finds the control and proves whose it is; the browser presses
#: it. The seam is one selector and one timeout: the browser does the hit
#: testing, so a control that is covered, has no size, or does not take
#: pointer events is refused by the browser instead of being acted on.
BrowserAction = Callable[[str, float], Awaitable[None]]


async def until_read(
    deadline: float,
    attempt: Callable[[], Awaitable[dict[str, Any]]],
    done: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    """Repeat a read-only observation until it is `done`, or the deadline passes.

    The observation is made at least once: a lookup that was never asked
    is not a lookup that found nothing. A read changes nothing, so the one
    question after the deadline costs the page nothing.

    The last answer is returned either way, so the caller can tell a
    lookup that worked from one that never did.
    """
    data: dict[str, Any] = {}
    while True:
        data = await attempt()
        if done(data):
            return data
        if deadline - time.monotonic() <= 0:
            return data
        await asyncio.sleep(STEP_WAIT)


async def step_once(
    deadline: float,
    attempt: Callable[[], Awaitable[dict[str, Any]]],
    done: Callable[[dict[str, Any]], bool],
) -> dict[str, Any]:
    """Run one step that may change the page.

    The deadline is absolute: the step is not started when it has already
    passed, and the browser is not asked at all. A step that reports
    `wait` has touched nothing, so it is asked again -- but only while
    there is time left. A step that failed outright is not asked again: it
    may have clicked something, and a second click would do it twice.
    """
    data: dict[str, Any] = {}
    while True:
        if left(deadline) <= 0:
            return data
        data = await attempt()
        if done(data):
            return data
        if deadline - time.monotonic() <= 0:
            return data
        await asyncio.sleep(STEP_WAIT)


def left(deadline: float, cap: float = 15.0) -> float:
    """The seconds left until `deadline`, capped, and never negative.

    There is no floor: a step that is given a budget the deadline does
    not have is a step that runs past it.
    """
    return max(0.0, min(cap, deadline - time.monotonic()))


def read_budget(deadline: float, cap: float = 15.0) -> float:
    """The timeout a read-only observation gets.

    A read that is asked after the deadline still gets a moment: it
    changes nothing, and its answer is the one the caller has to report.
    """
    return left(deadline, cap) or READ_TIMEOUT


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
