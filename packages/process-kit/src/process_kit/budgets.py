"""Every window the runner spends on its own, in one place.

The runner has a deadline, and then a CLEANUP with windows of its own: the
termination grace, the reap window, the tail window and the settle window.
They are all HERE, and nowhere else, so the cleanup has ONE upper bound and
the bound is a number a test can check instead of a claim in a docstring.

THE BOUND IS THE SUM OF THE WINDOWS, and every window is bounded on its
own: one window cannot be stretched by another, and the cleanup cannot run
for ever. The caller's own drain grace is NOT part of this sum - it is the
caller's window, and the library does not bound a window it gave away.

These are the INTERNAL windows. They are not part of the public contract:
a caller that has to name them would be carrying the runner's states, and
the runner's states are the runner's business.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

__all__ = ["BUDGETS", "Budgets"]


@dataclass(frozen=True, slots=True)
class Budgets:
    """The windows the runner owns, in seconds.

    - `poll` is how long the loop waits for a pipe event before it looks at
      the deadline, the cancel flag and the exit status again.
    - `terminate_grace` is how long the OWNED group is given to end by
      itself after it has been asked to with SIGTERM, before the survivors
      are killed. It is the group's window and not the leader's: the whole
      window passes whatever the leader does.
    - `reap` is how long a stopped child is given to be gone before it is
      left alone, for the strategy that is allowed to wait at all.
    - `reap_slack` is the same wait for the strategy that may NOT add a
      second to the deadline: the child is asked, never waited for.
    - `tail` is how long the pipes are drained after the group that held
      them was stopped.
    - `settle` is how long the readers of a child that ended on its own are
      given to reach EOF, for the strategy that has no drain grace of its
      own.
    """

    poll: float = 0.05
    terminate_grace: float = 0.5
    reap: float = 1.0
    reap_slack: float = 0.05
    tail: float = 0.2
    settle: float = 2.0

    def __post_init__(self) -> None:
        for name in (
            "poll",
            "terminate_grace",
            "reap",
            "reap_slack",
            "tail",
            "settle",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a number of seconds")
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite or value < 0:
                raise ValueError(f"{name} must be a finite number of seconds")

    def cleanup_upper_bound(self, drain_grace: float | None = None) -> float:
        """The most the cleanup of a run can take, in seconds.

        The bound is the sum of the windows the cleanup may spend: the
        termination window, the reap window, the tail window and the drain
        window. The drain window is the caller's drain grace when the run
        has one, and the runner's own settle window when it has not - the
        larger of the two, because a bound that is too small is a lie.

        The bound is an UPPER bound and not a prediction: the stages do not
        all happen at once, so a run that ends quickly spends less.
        """
        drain = self.settle if drain_grace is None else max(self.settle, drain_grace)
        return self.terminate_grace + self.reap + self.tail + drain


#: The windows this package spends. They are the library's own, and they
#: are the ones a test checks the cleanup against.
BUDGETS = Budgets()
