"""How a synchronous child is supervised: the policy, not the command.

The policy is the reusable half of a supervised run - the deadline, the
streams, the byte caps and the termination strategy. The command is in
`command.py`, and what a run PRODUCED is #84's contract. The three are
separate because they change for different reasons: a call reuses a policy
with a different command, and reuses a command with a different deadline.

Two things are deliberately NOT here:

- **the cancellation flag.** It belongs to ONE invocation. A policy that
  carried one would be reused with a stale flag and would cancel the wrong
  command, so it is per-invocation control (`Cancellation` below);
- **the application's own policy.** A shell's permission mode, an
  environment filter and a host's sanitized environment belong to the
  consumers, not to a neutral library.

The termination strategy is a small CLOSED set of two, and it has no default:
"own the whole tree" and "signal the direct child" are different promises
with different consequences, and a default would hand one of them to a caller
that never asked for it. A strategy says BOTH how the child is started and how
it is stopped, because the two cannot be chosen apart: a tree can only be
stopped if the invocation created the boundary that holds it, and a child
that was put in a boundary must be put there on purpose.

The package supports Linux alone, and the tree strategy uses the mechanism
Linux has for it: a cgroup v2 boundary (ADR 0009).
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass
from typing import Protocol

__all__ = [
    "Cancellation",
    "DirectChild",
    "OwnedProcessTree",
    "ProcessPolicy",
    "StreamMode",
    "TerminationStrategy",
]


class StreamMode(enum.Enum):
    """What happens to the child's streams. Three states, not two.

    - `INHERITED` - the child writes to this process's streams, and nothing
      is captured. The caller sees the output live and gets none of it back.
    - `CAPTURED` - stdout and stderr are captured separately.
    - `MERGED` - stderr is redirected into stdout, so the child's output is
      ONE interleaved log. A build's progress and its warnings stay in the
      order the child wrote them.
    """

    INHERITED = "inherited"
    CAPTURED = "captured"
    MERGED = "merged"


@dataclass(frozen=True, slots=True)
class OwnedProcessTree:
    """Stop the child AND every descendant that belongs to the boundary.

    THE BOUNDARY IS A CGROUP v2, CREATED FOR THIS INVOCATION ALONE. The
    parent is placed in it BEFORE it executes the command - so there is no
    window, not even a short one, in which the command runs outside the
    boundary - and every descendant the command creates inherits it. A
    cgroup is a property of the PROCESS: a descendant that calls
    `setsid()` or `setpgid()` changes its session and its process group,
    and it does NOT leave the boundary. That is the whole difference
    between a tree and a group, and it is why the strategy is named after
    the tree.

    WHAT IT GUARANTEES: the processes that are inside the boundary when the
    stop arrives are asked to END, and the ones that are still there when
    the grace is over are KILLED - as far as the caller's rights allow. A
    signal is BEST EFFORT: it reaches the members the caller may signal,
    and one that changed its credentials - a `sudo` that became root - may
    be beyond them. WHAT IT DOES NOT: it does not promise anything about a
    process a PRIVILEGED helper moved into another cgroup, and it does not
    remove the boundary while a process is still inside it.

    WHEN THE BOUNDARY CANNOT BE CREATED, THE SPAWN IS REFUSED. There is no
    fallback to a process group: a fallback that keeps the promise's words
    and drops its meaning is worse than a refusal, because the caller
    cannot see it. The direct-child strategy needs no boundary and keeps
    working without one.

    `drain_grace` is how long the readers of the pipes are given to reach
    EOF after the child is gone, in seconds: a descendant that inherited
    stdout keeps it open, and the read has to end at some moment. The grace
    belongs to THIS strategy and to no other - a strategy that does not own
    a tree has no drain to bound.

    `None` means NO drain wait at all, and it is legal only when there are no
    readers to wait for. A captured or merged stream HAS readers, so the
    policy refuses that combination instead of letting the next
    implementation decide what an unbounded wait means: "do not wait",
    "wait for ever" and "use a default" are three different promises, and
    only the first one is a value.

    `terminate_grace` is how long the TREE is given to end by itself after
    it has been asked to with SIGTERM, before the survivors are killed with
    SIGKILL. It is a BOUNDED escalation and not a wait for the tree to
    finish: the grace is over and the survivors are killed, whatever they
    are doing. Zero means the hard stop straight away - the tree is killed
    and never asked - which is the behaviour a caller that wants no grace at
    all asks for.

    THE GRACE IS THE TREE'S, NOT THE PARENT'S. The whole window passes,
    whatever the parent does: a parent that ends the moment it is asked
    leaves a descendant that is shutting itself down cleanly, and the
    descendant is what the grace is for.
    """

    drain_grace: float | None = None
    terminate_grace: float = 0.5

    def __post_init__(self) -> None:
        _positive_seconds(self.drain_grace, "the drain grace")
        _seconds(self.terminate_grace, "the terminate grace")


@dataclass(frozen=True, slots=True)
class DirectChild:
    """Signal the direct child only, and never wait for it afterwards.

    THE CHILD INHERITS THE CALLER'S SESSION AND PROCESS GROUP, exactly as a
    plain child does. This strategy never takes a new session for the child,
    never creates a boundary, and never signals a group or a cgroup: a
    boundary it did not ask for is a promise it does not make. In full:

    - the child inherits the caller's session and process group;
    - no ownership boundary is created, and none is needed;
    - the signal goes to the DIRECT CHILD only, and never to a group;
    - `killpg` is NEVER called;
    - when the signal does not take, the WAITING still ends at the deadline:
      nothing after it may push the answer past that moment.

    For a child this user may not be able to signal - a `sudo` that changed
    the uid is root's from its first instruction. The signal is best effort,
    the pipes are closed rather than read to the end, and the answer comes
    back ON TIME: the deadline ends the WAITING, and nothing after it may
    push the answer past that moment.

    This strategy never signals a group and never signals a tree.
    """


#: The closed set of supervision strategies. There is no third one, and no
#: callback: an open set would let a caller invent a termination rule the
#: library cannot reason about.
TerminationStrategy = OwnedProcessTree | DirectChild


class Cancellation(Protocol):
    """A per-invocation cancel flag.

    `trio.Event` satisfies it, and so does `threading.Event`, and so does
    anything else with an `is_set()`. It is not part of the policy: a cancel
    flag belongs to ONE call, and a policy that carried one would be reused
    with a stale flag.

    A `trio.Event` is the NATIVE one: the runner WAITS for it, and the
    cancellation arrives the moment it is set. A flag of another kind is
    ASKED for, at a bounded interval, because a flag in another thread
    cannot be waited on from here.
    """

    def is_set(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class ProcessPolicy:
    """The reusable half of a supervised run.

    Deeply immutable, and validated on the way in: a policy that cannot be
    honoured is refused here rather than half-applied at the pipe.

    - `timeout` is the deadline in SECONDS - a FINITE positive number, or
      `None` for no deadline. Zero is not a deadline (it is a run that must
      end before it starts), a boolean is not a number of seconds, and NaN
      and infinity are not deadlines at all: every one of them is refused
      rather than being read as "no deadline", which is what `run_bounded`
      does with a zero today. The change lands with the integration in #85.
      A consumer whose OWN callers pass a legacy zero translates it at its
      own boundary - there, a zero budget is `None` - because one
      consumer's legacy is not the library's business.
    - `stdout_cap`/`stderr_cap` are limits in BYTES, applied while the pipe
      is read, and `None` means NO cap. A cap on an inherited stream is
      refused: nothing is captured, so there is nothing to cap.
    - a CAPTURED or MERGED stream under the tree strategy needs the drain
      grace: the readers have to be told how long they may wait for an EOF
      that a descendant can hold open for ever. Without it the policy is
      refused, rather than left to an implementation that would have to
      invent a default.
    - `strategy` has no default. See `TerminationStrategy`.
    """

    strategy: TerminationStrategy
    timeout: float | None
    streams: StreamMode
    stdout_cap: int | None = None
    stderr_cap: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.strategy, (OwnedProcessTree, DirectChild)):
            raise ValueError(f"{self.strategy!r} is not a termination strategy")
        if not isinstance(self.streams, StreamMode):
            raise ValueError(f"{self.streams!r} is not a stream mode")
        _positive_seconds(self.timeout, "the timeout")
        _cap(self.stdout_cap, "stdout_cap")
        _cap(self.stderr_cap, "stderr_cap")
        if (
            isinstance(self.strategy, OwnedProcessTree)
            and self.strategy.drain_grace is None
            and self.streams is not StreamMode.INHERITED
        ):
            # A captured stream has READERS, and a reader that waits for an
            # EOF that never comes is the hang this strategy exists to
            # prevent. The grace is where that wait is bounded, so a captured
            # or merged stream cannot go without one.
            raise ValueError(
                "a captured or merged stream needs a drain grace: the tree "
                "strategy must say how long the pipe readers wait for EOF"
            )
        if self.streams is StreamMode.INHERITED and (
            self.stdout_cap is not None or self.stderr_cap is not None
        ):
            raise ValueError("an inherited stream cannot be capped: nothing is captured")
        if self.streams is StreamMode.MERGED and self.stderr_cap is not None:
            raise ValueError("a merged stream has one cap: the stderr cap has nowhere to go")


def _positive_seconds(value: float | None, name: str) -> None:
    """Refuse anything that is not a finite number of seconds.

    NaN compares false against everything, so a NaN deadline would never
    fire; an infinite one is not a deadline but an absence of one; and a
    boolean is a number only because Python says so.
    """
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number of seconds, or None")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        # An integer too large to be a float at all. It is not a number of
        # seconds, and it must be refused like any other bad value - not
        # raised as an overflow from the validator.
        finite = False
    if not finite or value <= 0:
        raise ValueError(f"{name} must be a finite positive number of seconds, or None")


def _seconds(value: float, name: str) -> None:
    """Refuse anything that is not a finite number of seconds.

    Zero is allowed here and only here: a grace of zero is the hard stop,
    which is a promise a caller may make. The rest is the same refusal the
    positive grace gets.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number of seconds")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite or value < 0:
        raise ValueError(f"{name} must be a finite number of seconds")


def _cap(value: int | None, name: str) -> None:
    if value is None:
        return
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{name} must be a number of bytes, or None")
