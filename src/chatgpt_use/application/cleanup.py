"""The cleanup of a run: its parts, and the failures among them.

A cleanup has more than one part - the worktree, the executor, the registry
of the calls in flight - and the parts are INDEPENDENT of each other: one
that fails must not skip the others, and the failure of one must not hide
the failure of another.

So every part runs, every part says whether it worked, and the FIRST failure
is the one the caller is told about. The rest of the failures are kept, so
that a report of a failed cleanup names everything that did not work and not
only the first thing that broke.

It is not a framework: it is the small thing that keeps three cleanups from
being three different shapes of the same `try`/`except`/`finally`.
"""

from __future__ import annotations

import atexit
import threading
from collections.abc import Callable
from typing import Any

__all__ = ["Cleanup", "UnclosedExecutors", "unclosed_executors"]


class Cleanup:
    """The parts of one cleanup, and what each of them achieved."""

    def __init__(self) -> None:
        self.failures: list[str] = []

    def part(self, what: str, action: Callable[[], bool]) -> bool:
        """Run one part of the cleanup, and record whether it worked.

        A part that RAISES is a part that failed: the failure is recorded
        and the parts after it still run. A part that answers "no" is a
        failure too - that is how the executor says that it still owns a
        process.
        """
        try:
            worked = bool(action())
        except Exception as exc:
            self.failures.append(f"{what}: {exc}")
            return False
        if not worked:
            self.failures.append(what)
        return worked

    @property
    def ok(self) -> bool:
        """Did every part of the cleanup work?"""
        return not self.failures

    @property
    def reason(self) -> str:
        """The first failure, as a message. Empty when nothing failed."""
        return self.failures[0] if self.failures else ""

    @property
    def reasons(self) -> str:
        """Every failure, as one message. Empty when nothing failed.

        A cleanup with three parts can fail three ways, and a report that
        names only the first of them hides the other two: whoever reads it
        fixes the first thing and finds the second one waiting.
        """
        return "; ".join(self.failures)

    def fail(self, what: str, reason: str = "") -> None:
        """Record a failure that happened outside a part.

        Some steps are not a plain callable - an `await` in the middle of a
        shutdown, for one - and they still have to say what they could not
        do. The failure is recorded in the same place as the others, so the
        report of a failed cleanup names everything that did not work.
        """
        self.failures.append(f"{what}: {reason}" if reason else what)


class UnclosedExecutors:
    """The executors a run could not close, and the owner that keeps them.

    A close that could not stop a process does not make the process go away.
    The executor owns that process, and the executor is the only thing that
    can stop it - so a workflow that could not close its executor does not
    FORGET it: it hands it here, and this owner keeps it and tries again.
    A process with no owner is a process nobody will ever stop.
    """

    def __init__(self) -> None:
        self._executors: list[Any] = []
        self._lock = threading.Lock()

    def adopt(self, executor: Any) -> None:
        """Take an executor that could not be closed."""
        with self._lock:
            if not any(item is executor for item in self._executors):
                self._executors.append(executor)

    @property
    def pending(self) -> int:
        """How many executors are still waiting to be closed."""
        with self._lock:
            return len(self._executors)

    def close_all(self) -> list[str]:
        """Try to close everything that was adopted; report what survived.

        An executor that closes cleanly is let go. One that could not stop
        what it owns stays here, and the next call tries again - so the
        ownership is never dropped while the process is still running.
        """
        failures: list[str] = []
        with self._lock:
            executors = list(self._executors)
        for executor in executors:
            cleanup = Cleanup()
            cleanup.part("bash: could not stop all processes", executor.close)
            if cleanup.ok:
                with self._lock:
                    if any(item is executor for item in self._executors):
                        self._executors.remove(executor)
            else:
                failures.extend(cleanup.failures)
        return failures


#: The owner of the executors that could not be closed. It is a module
#: level thing on purpose: the owner has to outlive the run that failed to
#: close its executor.
UNCLOSED_EXECUTORS = UnclosedExecutors()


def unclosed_executors() -> UnclosedExecutors:
    """The owner of the executors a run could not close."""
    return UNCLOSED_EXECUTORS


#: The last chance for a process nobody could stop: when the process goes
#: away, the owner tries once more before it does.
atexit.register(UNCLOSED_EXECUTORS.close_all)
