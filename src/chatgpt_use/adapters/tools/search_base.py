"""The result and the limits both `grep` backends share.

One type for "what the search found", so the executor and its callers do not
care which backend produced it. The limits that differ between backends stay in
their own module: ripgrep streams and bounds itself, the Python walk has to
budget its own traversal.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["GREP_MAX_LINE_CHARS", "GREP_MAX_MATCHES", "GrepResult"]

#: How many matching lines either backend returns.
GREP_MAX_MATCHES = 1_000
#: How long one returned line may be, in characters.
GREP_MAX_LINE_CHARS = 500


@dataclass(frozen=True, slots=True)
class GrepResult:
    """What the search produced, and whether a budget stopped it."""

    matches: list[str]
    stopped: str | None = None

    def render(self, pattern: str) -> str:
        body = "\n".join(self.matches) if self.matches else f"(no matches for {pattern!r})"
        if self.stopped is not None:
            body += (
                f"\n\n[grep stopped: {self.stopped}; the result is PARTIAL. "
                "Narrow the path or the pattern.]"
            )
        return body
