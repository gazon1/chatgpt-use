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

from collections.abc import Callable

__all__ = ["Cleanup"]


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
