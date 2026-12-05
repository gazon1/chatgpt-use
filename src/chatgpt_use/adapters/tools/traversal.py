"""One vocabulary for "did the walk finish?", shared by every traversal tool.

`grep`, `list_dir`, `list_skills` and `read_skill` all walk a tree and all
stop early for the same handful of reasons. They each used to say so in their
own way — a `stopped: str | None` here, a bare `bool` there, and in two places
not at all, where a walk that hit an unreadable directory or its visit budget
returned a result that looked complete.

Three states, and the third one is the one that was missing:

- **complete** — the whole tree was read.
- **partial** — a BUDGET stopped us. The result is real but incomplete, and the
  caller has to be told, because "no matches" from a walk that stopped is a
  wrong answer, not a cautious one.
- **failed** — an ERROR stopped us (an unreadable directory, a vanished entry).
  That is not the same fact as a budget: the tree may hold anything, and a
  caller that reports it as "nothing found" is inventing an answer.

`Traversal.merge()` keeps the WORST state, so a caller never has to reason
about which of two walks was less trustworthy.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

__all__ = ["Traversal", "TraversalState"]


class TraversalState(enum.Enum):
    """How much of the tree a walk actually read."""

    complete = "complete"
    partial = "partial"
    failed = "failed"

    @property
    def trustworthy(self) -> bool:
        """Can a caller conclude "there is nothing there"?"""
        return self is TraversalState.complete


@dataclass(frozen=True, slots=True)
class Traversal:
    """The state of one walk, and why it stopped if it did."""

    state: TraversalState = TraversalState.complete
    reason: str = ""

    @classmethod
    def complete(cls) -> Traversal:
        return cls()

    @classmethod
    def partial(cls, reason: str) -> Traversal:
        """A budget stopped the walk: real result, incomplete coverage."""
        return cls(TraversalState.partial, reason)

    @classmethod
    def failed(cls, reason: str) -> Traversal:
        """An error stopped the walk: the result cannot be trusted at all."""
        return cls(TraversalState.failed, reason)

    @property
    def stopped(self) -> bool:
        return self.state is not TraversalState.complete

    def note(self, kind: str) -> str:
        """The footer for a tool result, or "" when the walk was complete.

        One rendering, so every tool that walks a tree says the same thing the
        same way: a `PARTIAL` that means "a budget" and a `FAILED` that means
        "do not trust this" must not look alike.
        """
        if self.state is TraversalState.complete:
            return ""
        if self.state is TraversalState.partial:
            return (
                f"\n\n[{kind}: PARTIAL — {self.reason}. This result is real but "
                "incomplete: treat 'not found' as unknown, not as absent.]"
            )
        return (
            f"\n\n[{kind}: FAILED — {self.reason}. The result cannot be trusted; "
            "nothing can be concluded from it.]"
        )

    def merge(self, other: Traversal) -> Traversal:
        """The worse of the two states, keeping the first reason at that level."""
        order = {TraversalState.complete: 0, TraversalState.partial: 1, TraversalState.failed: 2}
        if order[other.state] > order[self.state]:
            return other
        return self
