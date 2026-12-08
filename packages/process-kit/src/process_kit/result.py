"""What a supervised run produced: one typed vocabulary, before any decoding.

Every consumer of a child process has to tell the ends apart, and none of them
is derivable from another: "the child chose to stop", "the deadline stopped
it", "the caller's flag stopped it", "the byte cap stopped it", "the pipe
failed under the runner", "the child finished but a descendant held the
pipe" and "it never started" are seven different facts. This module is the
ONE place that says them, so a caller does not have to read an exit status
and guess.

Three rules, and they are the rules the consumers' own contracts are built
on:

- **The captured output is BYTES.** The library never decodes: the bytes on
  the wire are what the child wrote, and a consumer that wants text decodes
  it with ITS OWN error policy (chatgpt-use replaces undecodable bytes,
  agent-isolation keeps them with surrogateescape). A library that decoded
  would pick one consumer's policy for the other.
- **A RETURN CODE ONLY WHEN THE CHILD SUPPLIED ONE.** A child that was
  killed by the deadline did not choose an exit status, and the `-9` the
  operating system reports for a killed process is not the child's answer.
  So the return code is `None` for a run we stopped and for a run that never
  started, and an `int` when the child finished on its own - whatever it was,
  zero or not.
- **A CHILD THAT REFUSED THE SIGNAL IS HANDED BACK, NOT LOST.** A child
  that changed its uid cannot be stopped by the user that started it, and
  the runner may not wait for it either. So the result carries it:
  `left_running` is the child itself - the process the runner started, not
  a number that names it - and the ownership of its group, and the caller
  owns the child until it stops it. A `TimedOut` that hid a live child
  would be a promise the runner cannot keep.
- **COMPLETE, PARTIAL, TRUNCATED AND STOPPED HAVE ONE DEFINITION.** They
  are properties of the result, not of a consumer's own vocabulary:
  *complete* means the captured bytes are the whole output, *partial* means
  they are a prefix, *truncated* means the byte cap is why, and *stopped*
  means WE stopped the child. A spawn failure has no output at all, so it is
  neither complete nor partial.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

import trio

from .backend import Boundary

__all__ = [
    "Cancelled",
    "Capped",
    "CaptureFailed",
    "Exited",
    "IncompleteCapture",
    "LeftRunning",
    "Outcome",
    "RawResult",
    "SpawnFailed",
    "SpawnFailureKind",
    "TimedOut",
]


class SpawnFailureKind(enum.Enum):
    """Why the child never started.

    The three kinds are the three answers a caller may act on differently:

    - `MISSING_EXECUTABLE` - there is no such command (ENOENT).
    - `PERMISSION_DENIED` - it is there and cannot be run: not executable,
      or a `noexec` mount, or a uid that may not execute it (EACCES, EPERM).
    - `OTHER` - any other operating-system refusal.

    A missing executable and a permission failure are DIFFERENT facts, and a
    caller that has to report one of them to a human needs to tell them
    apart: the first is a typo, the second is a policy.
    """

    MISSING_EXECUTABLE = "missing_executable"
    PERMISSION_DENIED = "permission_denied"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class Exited:
    """The child ran to its own end, and all of its output was captured."""


@dataclass(frozen=True, slots=True)
class TimedOut:
    """The deadline arrived and the child was stopped by it."""


@dataclass(frozen=True, slots=True)
class Cancelled:
    """The caller's cancel flag was set and the child was stopped by it."""


@dataclass(frozen=True, slots=True)
class Capped:
    """The byte cap was reached: the captured bytes are a prefix.

    The cap may have stopped the child, or the child may have finished on
    its own a moment later - the result's return code says which, and so
    does `stopped`.
    """


@dataclass(frozen=True, slots=True)
class CaptureFailed:
    """The capture FAILED: the pipe could not be read.

    The pipe failed under the runner - an operating-system error on the
    read - so the captured bytes are a prefix and no more are coming. This
    is not a cap and not a timeout: the limit was never reached and the
    deadline never arrived, and a caller that has to tell "the output was
    cut short" from "the output could not be read" cannot do it from an
    exit status.

    The child is stopped, because a pipe nobody reads blocks the child that
    writes to it. So the run carries no exit status of its own - unless the
    child had already finished before the pipe failed, in which case the
    status is its own and nothing was stopped.
    """


@dataclass(frozen=True, slots=True)
class IncompleteCapture:
    """The child finished, but the capture did not.

    The child's own output arrived, but the pipe never reached EOF inside the
    drain grace - usually because a DESCENDANT inherited it and was still
    alive. The pipe is still OPEN, which is what makes this an incomplete
    capture and not a failed one: a pipe that failed under the reader is
    `CaptureFailed`, and the two are not the same fact.
    """


@dataclass(frozen=True, slots=True)
class SpawnFailed:
    """The child never started at all.

    `errno` is the operating system's number when it gave one, and `message`
    is its text: enough detail to tell a missing command from a command that
    cannot be executed, and to say why.
    """

    kind: SpawnFailureKind
    errno: int | None = None
    message: str = ""

    def __post_init__(self) -> None:
        """Refuse a spawn failure that could not have happened.

        The kind is the FACT the caller branches on, so it has to be one of
        the kinds and not a string that looks like one. The errno is a
        number or nothing, and the message is text: a value that does not
        say what it says is refused here, where it is built.
        """
        if not isinstance(self.kind, SpawnFailureKind):
            raise ValueError("the spawn failure kind must be a SpawnFailureKind")
        if self.errno is not None and (
            not isinstance(self.errno, int) or isinstance(self.errno, bool)
        ):
            raise ValueError("the errno must be a number, or None")
        if not isinstance(self.message, str):
            raise ValueError("the message must be a string")


@dataclass(frozen=True, slots=True)
class LeftRunning:
    """The child was still running when the run ended, and it is the caller's now.

    The runner stopped the child the way the strategy promised, and the
    signal did not take: a child that changed its uid - a `sudo` that became
    root - refuses the signal of the user that started it. The runner cannot
    wait for it either, because the deadline ended the waiting, and it must
    not pretend the child is gone: a `TimedOut` that hides a live child is a
    promise the runner cannot keep.

    So the child is HANDED BACK: the process the runner started, and the
    ownership boundary it belongs to - the cgroup of the invocation, when
    the invocation had one. `stop_left_running` stops it and reaps it, and
    the caller owns the child until it does.

    THE HANDLE IS ABOUT THE INVOCATION, AND NOT ABOUT THE LEADER ALONE. A
    leader that ended is not the end of the tree it started: a descendant
    may still be inside the boundary, and that descendant belongs to nobody
    now. So a handle that carries a boundary is about the TREE, and it is
    handed back even when the leader ended and chose its exit status - the
    outcome says how the leader ended, and the handle says what is still
    running.

    THE HANDLE IS THE PROCESS, NOT A NUMBER THAT NAMES IT. A pid is not an
    identity: the operating system hands the number to somebody else as
    soon as the process is gone, and a handle that carried only a number
    could stop a stranger's process - or a stranger's whole group. So the
    handle keeps the process itself AND THE DESCRIPTOR that refers to it:
    the descriptor is what the signal goes out through, and the process
    behind it is the one the runner started, whatever happened to its
    number since.
    """

    process: trio.Process
    boundary: Boundary | None = None
    pidfd: int | None = None

    def __post_init__(self) -> None:
        """Refuse a handle that does not hold the process it names.

        The handle has to hold the very process the runner started - a name
        or a number is not a process - and the boundary is either this
        invocation's own or nothing: a caller that has to decide whether it
        may signal a whole tree decides it on THIS value.
        """
        if not isinstance(self.process, trio.Process):
            raise ValueError("the handle holds the process the runner started")
        if self.boundary is not None and not isinstance(self.boundary, Boundary):
            raise ValueError("the boundary is an ownership boundary or nothing")
        if self.pidfd is not None and (
            not isinstance(self.pidfd, int) or isinstance(self.pidfd, bool) or self.pidfd < 0
        ):
            raise ValueError("the descriptor is a descriptor or nothing")

    @property
    def owns_tree(self) -> bool:
        """Does this handle own a whole tree?

        True when the invocation created the boundary the child is in, and
        False for the direct-child strategy, which owns no boundary and
        promises nothing about the descendants.
        """
        return self.boundary is not None

    @property
    def pid(self) -> int:
        """The child's pid, for a caller that has to talk about it.

        It is the child's OWN number, read from the process itself, and
        not a copy that could outlive it and be handed to somebody else.
        """
        return self.process.pid


#: The closed set of ways a supervised run can end. There is no seventh kind
#: and no open base: a caller that has to branch on the end can branch on a
#: closed set, and a new end is a new type rather than a new string.
Outcome = Exited | TimedOut | Cancelled | Capped | CaptureFailed | IncompleteCapture | SpawnFailed


def _exit_status(value: int | None, message: str) -> None:
    """Check that a value is the child's OWN exit status.

    A boolean is an integer only because Python says so, and a status of
    `True` is not an exit status of anything.
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(message)


@dataclass(frozen=True, slots=True)
class RawResult:
    """What a supervised run produced.

    `stdout` and `stderr` are the captured BYTES, exactly as the child wrote
    them; `returncode` is the child's own exit status, or `None` when the
    child never supplied one (we stopped it, or it never started).

    `left_running` is the child that was still running when the run ended:
    the signal did not take, so the caller owns it now and may stop it with
    `stop_left_running`. It is `None` for every run that left nothing
    behind.

    `cleanup_error` is a failure of the CLEANUP, and not of the run: the
    ownership boundary that could not be removed, for instance. It is
    reported beside the outcome and never over it - a run that timed out
    does not become a successful run because its cleanup stumbled.

    `cleanup_errors` are ALL the failures of the cleanup, in the order they
    happened. `cleanup_error` is the FIRST of them - the cause the others
    follow from - and a later failure never replaces it: the refusal of a
    kill is the reason the boundary was left behind, and a report that only
    said "the boundary is still there" would have lost the reason.

    The combinations the contract does not allow are REFUSED here, where the
    mistake is made, and not in every consumer that reads the result: an
    exited run always carries the child's own exit status, a run we stopped
    never carries one, a spawn failure carries neither an exit status nor
    any output, and a run that left a child running says so and says nothing
    else about it.

    THE HANDLE IS ABOUT THE INVOCATION. A handle that carries a boundary is
    about the TREE: the leader of a tree may have ended and chosen its exit
    status while a descendant of the invocation is still inside the
    boundary, and the caller owns that descendant from then on. So a tree
    that is not over may be reported with the outcome of its leader - the
    two are different facts, and the result carries both.
    """

    def __post_init__(self) -> None:
        """Refuse the combinations this contract does not allow."""
        if not isinstance(self.stdout, bytes) or not isinstance(self.stderr, bytes):
            raise ValueError("the captured output is bytes")
        if self.cleanup_error is not None and not isinstance(self.cleanup_error, BaseException):
            raise ValueError("the cleanup failure is an exception or nothing")
        if not isinstance(self.cleanup_errors, tuple) or not all(
            isinstance(error, BaseException) for error in self.cleanup_errors
        ):
            raise ValueError("the cleanup failures are exceptions")
        outcome = self.outcome
        if isinstance(outcome, Exited):
            _exit_status(self.returncode, "an exited run carries the child's own exit status")
        elif isinstance(outcome, TimedOut | Cancelled):
            if self.returncode is not None:
                raise ValueError("a run we stopped carries no exit status")
        elif isinstance(outcome, Capped):
            if self.returncode is not None:
                _exit_status(self.returncode, "a capped run carries an exit status or none")
        elif isinstance(outcome, CaptureFailed):
            if self.returncode is not None:
                _exit_status(
                    self.returncode,
                    "a failed capture carries the child's own exit status or none",
                )
        elif isinstance(outcome, IncompleteCapture):
            _exit_status(
                self.returncode,
                "an incomplete capture still ended with the child's own exit status",
            )
        elif isinstance(outcome, SpawnFailed):
            if self.returncode is not None or self.stdout or self.stderr:
                raise ValueError("a spawn failure has no output and no exit status")
        else:
            raise ValueError(f"{outcome!r} is not one of the seven outcomes")
        if self.left_running is not None:
            if not isinstance(self.left_running, LeftRunning):
                raise ValueError("the child that is still running is a LeftRunning or nothing")
            if isinstance(outcome, SpawnFailed):
                raise ValueError("a spawn that failed leaves no child running")
            # THE HANDLE IS ABOUT THE INVOCATION, AND NOT ABOUT THE LEADER
            # ALONE. A handle that carries a boundary is about the TREE: the
            # leader may have ended and chosen its exit status while a
            # descendant of the invocation is still inside the boundary, and
            # that descendant belongs to nobody now. A handle without a
            # boundary is about the child itself, and the rules of a child
            # are the rules that have always been here.
            tree = self.left_running.boundary is not None
            if not tree:
                if isinstance(outcome, Exited | IncompleteCapture):
                    raise ValueError("a finished run leaves no child running")
                if self.returncode is not None:
                    raise ValueError("a child that chose its exit status is not running")

    outcome: Outcome
    stdout: bytes = b""
    stderr: bytes = b""
    returncode: int | None = None
    left_running: LeftRunning | None = None
    cleanup_error: BaseException | None = None
    cleanup_errors: tuple[BaseException, ...] = ()

    @property
    def complete(self) -> bool:
        """The captured bytes are the WHOLE output.

        True only for a run that ended with the child's own exit and nothing
        cut short. An inherited stream has nothing to capture, so it is whole
        by having nothing in it.
        """
        return isinstance(self.outcome, Exited)

    @property
    def partial(self) -> bool:
        """The captured bytes are a PREFIX of the output, for any reason.

        The honest question for most callers is this one and not
        `complete`: a diff read through a cap and a diff cut short because a
        descendant held the pipe are both incomplete answers, and a caller
        that hands either back unlabelled claims completeness.
        """
        return isinstance(
            self.outcome, Capped | CaptureFailed | IncompleteCapture | TimedOut | Cancelled
        )

    @property
    def truncated(self) -> bool:
        """The BYTE CAP is why the output is a prefix.

        One meaning, because a caller deciding whether to report "the output
        hit its limit" cannot act on "a descendant left the pipe open": the
        remedies differ.
        """
        return isinstance(self.outcome, Capped)

    @property
    def stopped(self) -> bool:
        """WE stopped the child (the deadline, the cancel flag or the cap).

        A cap the child reached ON ITS OWN - it wrote more than the cap and
        finished a moment later - stopped nothing, so the run is not stopped
        even though the output is a prefix. The return code is what says
        which of the two happened: no return code means we stopped it.

        A child that REFUSED the signal is the third case, and the honest
        one: the runner tried and the child is still running, so the run
        stopped nothing - and the result says so in `left_running`.
        """
        if isinstance(self.outcome, TimedOut | Cancelled):
            return self.left_running is None
        if isinstance(self.outcome, Capped | CaptureFailed):
            return self.returncode is None and self.left_running is None
        return False

    @property
    def stdout_bytes(self) -> int:
        """How many bytes of stdout were kept."""
        return len(self.stdout)

    @property
    def stderr_bytes(self) -> int:
        """How many bytes of stderr were kept."""
        return len(self.stderr)
