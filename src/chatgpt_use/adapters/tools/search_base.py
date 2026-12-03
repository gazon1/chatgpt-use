"""The result and the limits both `grep` backends share.

One type for "what the search found", so the executor and its callers do not
care which backend produced it. The limits that differ between backends stay in
their own module: ripgrep streams and bounds itself, the Python walk has to
budget its own traversal.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .traversal import Traversal, TraversalState

__all__ = ["GREP_MAX_LINE_CHARS", "GREP_MAX_MATCHES", "GrepResult"]

#: How many matching lines either backend returns.
GREP_MAX_MATCHES = 1_000
#: How long one returned line may be, in characters.
GREP_MAX_LINE_CHARS = 500


@dataclass(frozen=True, slots=True)
class GrepResult:
    """What the search produced, and how much of the tree it actually read.

    `traversal` is the shared vocabulary: complete, partial (a budget) or
    failed (an error). The READER of this result needs the difference — a walk
    that stopped says nothing about the part it never reached, and a walk that
    failed says nothing at all.
    """

    matches: list[str]
    traversal: Traversal = field(default_factory=Traversal)

    @property
    def stopped(self) -> str | None:
        """The reason it is not a complete result, or `None` when it is."""
        return self.traversal.reason if self.traversal.stopped else None

    @property
    def complete(self) -> bool:
        """Can "no matches" be read as "there is nothing there"?"""
        return self.traversal.state is TraversalState.complete

    def render(self, pattern: str) -> str:
        body = "\n".join(self.matches) if self.matches else f"(no matches for {pattern!r})"
        if self.traversal.stopped:
            body += self.traversal.note("grep")
        return body
