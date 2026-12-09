"""The one way to start and supervise a child process.

ONE THREAD OWNS EVERY DESCRIPTOR. The runner multiplexes the child's pipes
with `selectors.DefaultSelector` instead of running a reader thread and a
writer thread per stream. A thread per pipe is the obvious way to write this,
and it is why a thread-based runner needs a watchdog for its own watchdog: a
writer blocked on a pipe nobody reads cannot be stopped, only waited for, and
a reader blocked on a pipe a descendant holds open cannot be joined either.
One loop owns the descriptors, so there is nothing to leak: when `run`
returns, every descriptor is closed and no thread outlives the call.

THE DEADLINE IS THE BUDGET, AND IT IS CHECKED FIRST. The wait loop asks
three questions in an order, and the order is the contract: was this run
cancelled, is the budget gone, has the child finished. The cancel flag wins
over the deadline, because it names THIS run; the deadline wins over an
exit, because a run that used up its budget is not a run that finished
inside it - and the runner cannot know when the child actually finished,
only that it had finished by the time the runner looked. A run we stopped
carries no exit status, so a timeout is a timeout and not an exit.

THE CHILD IS OWNED FROM THE MOMENT IT IS STARTED. Every way out of the
supervisor - the deadline, the cancel flag, the byte cap, a pipe that failed
under the reader, an exception - ends with the child stopped the way the
strategy promised and the descriptors closed. An exception is PASSED ON to
the caller, never swallowed into a result: a child left running behind an
exception is a process nobody owns any more.

A CHILD THAT REFUSED THE SIGNAL IS HANDED BACK. The runner stopped it the
way the strategy promised and the signal did not take - a child that
changed its uid refuses the signal of the user that started it - and the
deadline ended the waiting, so the runner may not wait for it either. A live
child nobody holds is a process nobody can stop, so the result carries it:
`left_running` is the CHILD ITSELF and the ownership of its group, and the
caller owns the child until `stop_left_running` ends it. It is the process
and not a number that names it, because a pid is handed to somebody else
as soon as the process is gone, and a library that stopped a pid would stop
whoever got it next.

THE LEADER IS NOT REAPED UNTIL THE CLEANUP IS DONE. The exit of the child is
noticed WITHOUT reaping it, and the leader is reaped after the pipes are
drained and the group is settled. A reaped leader's pid may be handed to
another process, and the group it led may be handed to another group - so a
group kill sent after the reap can land on a stranger's group. While the
leader is ours - a zombie keeps its pid - the group id is ours too. And the
ownership is PROVED before the signal goes out: the leader has to be
waitable as our child, and a leader we cannot ask about is a leader whose
number may be somebody else's by now - the group is then left alone, and
the run says so instead of reaching for it. There is no fallback to the
poll, which reaps: the package supports Linux only, and a fallback that
quietly gave the ownership up would put the group back in the hands of a
number that may belong to somebody else.

THE HOST HAS A PRECONDITION, AND IT IS CHECKED. The proof above rests on
the leader being waitable as our child, and a process that set SIGCHLD to
SIG_IGN has its children reaped by the kernel: the leader is not waitable,
its exit status cannot be taken, and the number of the group may be handed
to somebody else. Such a host is REFUSED before the child is started, and
the refusal says why - a group kill that cannot be proven is a group kill
that may land on a stranger.

THE OTHER TWO WAYS OF LOSING THAT PROOF ARE PRECONDITIONS, AND THEY ARE NOT
CHECKED. `SA_NOCLDWAIT` is `SIG_IGN` set from C, and Python cannot see it;
a reaper of the caller's own takes the status of the library's children at
runtime, and the library cannot ask about a child it no longer owns. So the
library does not pretend to have refused a host it cannot recognise: it says
what the caller must not do, and when the ownership is lost anyway the run
does not report a cleanup that finished - the group is not reached for, and
the handle comes back to the caller.

THE DEADLINE BOUNDS THE CHILD, AND TWO WINDOWS MAY ANSWER LATER. The
deadline is the budget for the child's own execution, and nothing the
runner does to the child may push the answer past it. The CAPTURE is one
thing that may answer later: a child that ends on its own may leave a
descendant holding the pipe, and the readers are given the strategy's drain
grace to reach EOF. That window is a separate, bounded budget - the drain
grace, or the settle window where the strategy has none - and it is not
taken away from a run that was STOPPED: a run that spent its budget has
its readers closed at once.

The ESCALATION has a window of its own, and it belongs to the GROUP: the
owned group is asked to end and is given the terminate grace to do it, and
the whole window passes whatever the leader does. A leader that ends the
moment it is asked does not shorten it - the descendant that is shutting
itself down cleanly is what the grace is for, and a grace that ended with
the leader would be a grace the descendant never had. The window is bounded
too, and a run that was STOPPED gets no second one: the group was already
asked to end and already waited, so the cleanup that settles the group a
second time is the hard stop.

AN EXCEPTION DOES NOT LOSE THE CHILD. A run that ends in an exception still
owns the child it started, and the cleanup stops it the way the strategy
promised. A child that REFUSED the signal is not lost with the error: the
handle travels with the error, and the caller owns the child from then on.
The error that propagates is the one that broke the run - a
`KeyboardInterrupt` stays a `KeyboardInterrupt` - and a failure of the
cleanup is reported beside it, never over it.

A CLEANUP THAT FAILED is a last attempt and not a surrender. A leader that
is gone is not a group that is gone - the descendants of an owned group stay
in it after the leader left it - so the group is asked to end once more,
hard, and while the leader is still ours. A group that could not be reached
comes back with the error, and the leader stays UNREAPED: its number is
what the group is identified by, and a group that outlives the run is a
group nobody owns.

AN EMPTY GROUP IS ASKED ABOUT TWICE, AND STOPPED IN BETWEEN. The members of
the group are read out of `/proc`, and the read is a SNAPSHOT: a member
that forks while the read is made leaves a child the read cannot see. So a
group that looks empty is asked about again, and only two looks in a row
that find nothing running make the group empty - and a group that is not
confirmed empty is not a stopped group, whatever the leader did.

A HARD STOP goes out between the two looks, and that is what catches the
child a look could not see: it is killed before the next look has to find
it. The hard stop goes out while the OWNERSHIP can still be proved, and it
goes out ONCE - stopping the group again says nothing the first stop did
not. The look is still a look and not a proof: a member that forks after
that stop can still leave a child the last look cannot see. A process
group is not a containment mechanism, and the promise is the narrow honest
one - the group is not left behind on purpose, and a group that could not
be stopped comes back to the caller with its handle.

THE GROUP IS SETTLED ON EVERY ENDING, AND NOT ONLY ON THE BAD ONES. A run
that finished on its own may still own a member: a descendant that closed
the pipes it inherited and went on working belongs to this invocation, and
a group that outlives the run is a group nobody owns. So the owned group is
settled after the capture - whether the capture finished or not - and the
direct-child strategy owns no group and asks nothing.

THE EXIT STATUS IS THE CHILD'S OWN, OR IT IS NOTHING. The status is taken
from the operating system with `waitpid`, and not with `Popen.wait()` or
`Popen.poll()`: when the child has been reaped by somebody else, CPython
turns the `ECHILD` into the status 0 - so a command that failed would be
reported as a command that succeeded. A run that cannot know the status
says so, and it raises instead of reporting a status that was made up. The
runner never reports a zero it did not get.
"""

from __future__ import annotations

import contextlib
import enum
import os
import selectors
import subprocess
import sys
import time
from typing import Any

from . import backend
from .backend import UnsupportedHost
from .budgets import BUDGETS
from .command import CommandSpec
from .result import (
    Cancelled,
    Capped,
    CaptureFailed,
    Exited,
    IncompleteCapture,
    LeftRunning,
    Outcome,
    RawResult,
    SpawnFailed,
    SpawnFailureKind,
    TimedOut,
)
from .supervision import (
    Cancellation,
    OwnedProcessGroup,
    ProcessPolicy,
    StreamMode,
)

__all__ = ["left_running_of", "run", "stop_left_running"]

#: How many bytes one read asks for.
_CHUNK = 65536

#: How long the runner waits between two looks at the members of the group.
#: The look is a walk of `/proc`, so it is not made every millisecond.
_GROUP_TICK = 0.01

#: The word CPython uses for a child that is DEAD and whose status is not
#: known: `Popen.__del__` leaves the status alone when it is set, and warns
#: about a child that is still running when it is not. A child that somebody
#: else reaped is dead - the runner just cannot say how it ended - and it
#: must not be left looking like a child that is still running.
_DEAD = sys.maxsize


class _Reason(enum.Enum):
    """Why the run ended, in the runner's own words.

    The runner says why a run ended before the public vocabulary is
    decided: the reasons are private and closed, because a string that is
    misspelled is a run that answers with the wrong thing. The caller
    never sees them - it sees the outcome, and the outcome is decided by
    what actually happened.
    """

    EXITED = "exited"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    CAPPED = "capped"
    CAPTURE_FAILED = "capture_failed"


class _Reaped(enum.Enum):
    """How the child went away, and what that leaves the library holding.

    The three are three different facts, and the difference between the
    first two is the whole ownership model of this package:

    - `OURS` - the child is gone and WE reaped it: its status is ours, and
      its number is ours to release.
    - `LOST` - the child is gone and SOMEBODY ELSE reaped it: the status
      is not ours to know, and the ownership of its number is lost with
      it - the group it led may be another group's by now.
    - `RUNNING` - the child is still there, and it is the caller's.

    A child that is gone is a child that does not run any more, whichever
    of the two it is - but only the first one says that the library may
    release the number. So `LOST` is never read as a cleanup that
    finished, and never as a group that was stopped: the two facts are
    kept apart, and a caller that has to know asks about the group itself.
    """

    OURS = "ours"
    LOST = "lost"
    RUNNING = "running"


def _now() -> float:
    """The clock the DEADLINE is measured against.

    One function, so a test can put the deadline and the child's exit in a
    known order instead of hoping the scheduler does it for them.
    """
    return time.monotonic()


def _group_stopped(proc: subprocess.Popen[Any], window: float) -> bool:
    """Is the owned group STOPPED - and is that an answer we may give?

    The stop of the group says that the signal went out; it does not say
    that every member took it - a member that changed its credentials
    refuses the signal of the user that started it - and the end of the
    leader says nothing about the members that stayed in the group at all.
    So the group is asked about APART, and the answer decides whether the
    group may be left alone or whether it has to be handed back.

    The wait is BOUNDED: a member that cannot be signalled does not end,
    and a wait that could run for ever is not a wait.

    THE ANSWER IS TAKEN TWICE, because the look is a SNAPSHOT. The members
    are read out of `/proc`, and a member that forks WHILE the snapshot is
    taken leaves a child the snapshot cannot see: a new pid lands in the
    middle of the range, and the walk has already passed it. So a group
    that looks empty is asked about AGAIN, a tick later, and only TWO looks
    in a row that find nothing running make the group empty. A member that
    forked between the two looks is found by the second one - and a child
    that is not running any more is not a survivor, so the second look
    answers about what is left.

    AND THE GROUP IS HARD STOPPED BETWEEN THE TWO LOOKS, which is what
    makes the second look worth taking. Two looks are not a proof either:
    the member that forks while the SECOND look is taken leaves a child
    that look cannot see as well. The hard stop that follows a look catches
    the child the look could not see - it is killed before the next look
    has to find it - so a member that forks while the look is taken cannot
    leave a child behind. The group is asked about, stopped hard, asked
    about again, and only two looks in a row that find nothing running,
    with a hard stop between them, make the group stopped.

    The hard stop goes out only while the OWNERSHIP can be proved: a
    leader we cannot ask about is a leader whose number may be somebody
    else's by now, and the group is then left alone - and it is not called
    stopped either. A lost ownership is not a cleanup that finished.

    A look that found a member is not remembered: the group is asked about
    until it looks empty twice, and the answer is not given while the
    window lasts.
    """
    stop = _now() + window
    empty = False
    stopped = False
    while True:
        if not _ours(proc):
            # The ownership is LOST: the group may be another group's by
            # now, so it is not reached for, and it is not called stopped.
            return False
        if backend.group_alive(proc):
            # Something is still running in the group: the answer is not
            # given, and the next look has to find the group empty twice.
            empty = False
        elif empty:
            # Two looks in a row found nothing running: the group is empty.
            return True
        else:
            # The first look found nothing: it is asked again, because the
            # look is a snapshot and a snapshot can miss a member that
            # forked while it was taken.
            empty = True
        if not stopped:
            # The HARD STOP between the two looks is what catches the child
            # a look could not see: it is killed here, before the next look
            # has to find it. It goes out ONCE - the group is stopped, and
            # stopping it again says nothing that the first one did not.
            _kill_group(proc, 0.0)
            stopped = True
        if _now() >= stop:
            # The window is over, and the group was NOT seen empty twice: it
            # is not confirmed empty, and it is not called empty.
            return False
        time.sleep(_GROUP_TICK)


def _group_settled(proc: subprocess.Popen[Any], policy: ProcessPolicy) -> bool:
    """Is the group this run owns STOPPED, and is that ours to say?

    The direct-child strategy owns no group, so the question is not asked
    at all: there is nothing to ask about, and a descendant that the direct
    child strategy leaves alone is a documented limit, not a group that
    outlived the run. The group strategy asks it, and the answer is the
    group's and not the leader's: the group is confirmed empty - with a
    hard stop between the two looks - or it is not stopped, and the caller
    keeps the handle.
    """
    if not isinstance(policy.strategy, OwnedProcessGroup):
        return True
    return _group_stopped(proc, BUDGETS.reap)


def _stopped_now(proc: subprocess.Popen[Any], policy: ProcessPolicy, window: float) -> bool:
    """Is the owned group STOPPED now - the leader ended AND nothing runs in it?

    The handle that came back from the first attempt may be STALE: the
    second attempt reached the group, and the group may be stopped now. The
    two facts are asked apart: the leader has to have ENDED - without being
    reaped, because its number is what the group is identified by - and the
    group must hold nothing that RUNS.

    The window is the one the cleanup has left: a group that was never
    asked about still has the reap window, and a group that WAS asked about
    has none. So the question is asked inside the bound the library
    promises, and never outside it.
    """
    if window <= 0.0 or not isinstance(policy.strategy, OwnedProcessGroup):
        return False
    half = window / 2
    if not _wait_ended(proc, half):
        # The leader has not ended, or the ownership of it is lost: the
        # group cannot be said to be stopped.
        return False
    return _group_stopped(proc, max(0.0, window - half))


def run(
    command: CommandSpec,
    policy: ProcessPolicy,
    *,
    cancelled: Cancellation | None = None,
    stdin: bytes | None = None,
    inherit_stdin: bool = False,
) -> RawResult:
    """Run `command` under `policy`, and say how it ended.

    `cancelled` is the per-invocation cancel flag and `stdin` is the
    per-invocation payload: neither belongs to the command or the policy,
    because both belong to ONE call.

    THE CHILD'S STDIN HAS THREE STATES, and they are three different
    promises: a payload is written to the child, an inherited stdin is the
    CALLER's own, and a child that gets neither reads the empty device and
    sees an EOF at once. A consumer whose child inherits the caller's stdin
    - a shell that may read from it - cannot be ported onto a library that
    only knows the two other states, so the third one is here and it is
    named. A payload AND an inherited stdin are two different sources of
    the same stream, and they are refused together.

    A child that never started is not an exception: it is a `SpawnFailed`
    outcome, so a caller can tell a missing command from a child that chose
    a non-zero exit without catching anything.

    An exception is passed on unchanged - its type, its message and its
    traceback are the caller's own - and the child that could not be
    stopped rides along on it: `left_running_of` is how a caller gets it.
    """
    # A process that set SIGCHLD to SIG_IGN has its children reaped by the
    # kernel: the leader is not waitable, its exit status cannot be taken,
    # and the ownership of the group it led cannot be proved. The run is
    # refused BEFORE the child is started, and the refusal says why.
    if backend.sigchld_ignored():
        raise UnsupportedHost(
            "the process set SIGCHLD to SIG_IGN: the kernel would reap the "
            "child, and the library could not prove that the child, and the "
            "group it leads, are still its own"
        )
    if inherit_stdin and stdin is not None:
        raise ValueError(
            "the payload and the inherited stdin are two different sources "
            "of the same stream: a child has one stdin"
        )
    kwargs: dict[str, Any] = _streams(policy.streams)
    if stdin is not None:
        kwargs["stdin"] = subprocess.PIPE
    elif inherit_stdin:
        # The caller's own stdin, exactly as a plain child inherits it.
        kwargs["stdin"] = None
    else:
        # No payload and no inheritance: the child reads the empty device,
        # and sees an EOF at once instead of waiting for a reader that is
        # never going to come.
        kwargs["stdin"] = subprocess.DEVNULL
    # The group strategy owns a fresh session, so the group is the child's own
    # and this invocation owns it. The direct-child strategy inherits the
    # caller's session and group, exactly as a plain child does. The backend
    # decides: the spawn options are the platform's, not the runner's.
    kwargs.update(backend.spawn_options(policy.strategy))
    if command.cwd is not None:
        kwargs["cwd"] = str(command.cwd)
    if command.env is not None:
        kwargs["env"] = dict(command.env)
    if command.pass_fds:
        kwargs["pass_fds"] = command.pass_fds

    try:
        proc = subprocess.Popen(list(command.argv), **kwargs)  # noqa: S603 - an explicit argv
    except OSError as error:
        return RawResult(outcome=_spawn_failure(error, command))

    # From here the child is OURS: it was started, and whoever started it is
    # responsible for it until it is gone. An exception on the way - a
    # descriptor that would not register, a keyboard interrupt - must not
    # leave it running behind our back, so the SUPERVISOR finalizes the run
    # the same way every other ending does, and the exception is passed on
    # to the caller. The finalization is not done here: it is the ONE path,
    # and a second one here would be a second cleanup order to keep in step.
    try:
        return _supervise(proc, policy, cancelled=cancelled, stdin=stdin)
    finally:
        _close(proc)


def _streams(streams: StreamMode) -> dict[str, Any]:
    """The `Popen` streams for a stream mode.

    `INHERITED` is the child's own stdout and stderr - nothing is captured,
    so nothing can be capped. `CAPTURED` keeps the two apart. `MERGED` sends
    stderr into stdout, so the child's output is ONE interleaved log.
    """
    if streams is StreamMode.INHERITED:
        return {"stdout": None, "stderr": None}
    if streams is StreamMode.CAPTURED:
        return {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    return {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}


def stop_left_running(child: LeftRunning) -> bool:
    """Stop what the run handed back, and reap it.

    The handle is the invocation's OWNERSHIP of what is still running: the
    child itself, or the GROUP that outlived it. The child refused the
    signal the runner sent, so it was STILL RUNNING when the run ended, and
    the caller owns it from that moment. This is the other end of that
    promise: the child is stopped here, and it is reaped, so it does not
    stay behind as a zombie.

    The group is signalled only when this invocation created it. A group
    that belongs to somebody else is not ours to kill, and the handle says
    which group this is. And the group is signalled WHETHER THE LEADER IS
    STILL RUNNING OR NOT: a leader that ended is not a group that ended,
    and the members that stayed in the group are the ones that are still
    there.

    THE GROUP AND THE LEADER ARE ASKED APART, and the answer is about
    both. A leader that ended says nothing about the members that stayed
    in the group it led, so the end of the leader is never the proof that
    the group is gone: the group is asked, and a group that could not be
    reached is not a stopped group - whatever happened to the leader.

    A LOST OWNERSHIP IS NOT A STOPPED GROUP EITHER. The ownership of the
    group rests on the leader being waitable as our child, and a leader
    somebody else reaped cannot be asked about: its number may be somebody
    else's by now, and the group it led may be another group's. The group
    is then left alone - reaching for it could stop a stranger - and the
    answer is False: the library cannot prove that the group is stopped,
    and it does not say that it is.

    The signal goes through the PROCESS the handle holds, never through a
    bare number: the handle keeps the child unreaped, so its pid is still
    reserved and cannot be handed to somebody else, and the process knows
    whether it is still alive. A child that died on its own is not
    signalled at all - there is nothing to stop, and its number may already
    belong to somebody else.

    True when EVERYTHING the handle holds is GONE, and False when it is
    not: a signal the operating system refused is not a stopped child, and
    a group that is still there is not a stopped group. Neither may be
    dressed up as one, and the leader's end may not be dressed up as the
    group's end either.

    The leader is reaped only when the group is gone: an unreaped leader
    keeps its number, and the number is what the group is identified by -
    so a group that outlives the caller's attempt keeps the number that
    identifies it, and the next attempt is still safe.

    THE HANDLE MAY BE ASKED TWICE, and the answer does not change: a stop
    that already happened is not undone by asking again, and the answer is
    the one the first call gave.
    """
    # The handle is CLOSED: the process and the ownership of the group are
    # the library's, and the caller gets the one operation. Reading them
    # here is the package reading its own state, not the caller being given
    # the process to manage.
    process = child._process
    if child._owns_group:
        # The GROUP is what is still running: the leader may have finished
        # long ago, and the members that stayed in the group are not. The
        # stop is the hard one - no grace, no asking.
        if not _ours(process):
            # The leader is not waitable as our child any more: it was
            # reaped - by an earlier call of this one, or by somebody else -
            # and its number may be somebody else's by now. The group is not
            # ours to signal, and the library cannot say anything about it
            # either: the number the group is identified by may name another
            # group by now, so no question about it has our answer in it.
            #
            # So the answer is NOT a stopped group. A lost ownership is not
            # a cleanup that finished, and it is not a group that is gone:
            # the two are different facts, and the library reports the one
            # it can prove. The caller that has to know may look at the
            # group itself - the number the handle exposes is the group's own
            # id - but the library does not dress a lost ownership up as a
            # finished cleanup.
            #
            # The ONE exception is the leader WE reaped - in an earlier call
            # of this one, and after that call stopped the group. The handle
            # holds a process that is gone, and nothing of it is running: the
            # answer is the one that call gave, and asking the handle twice
            # does not change it. A leader somebody ELSE reaped has no
            # status of ours, and it says so in the return code the process
            # was given.
            return process.returncode is not None and process.returncode != _DEAD
        if not _kill_group(process, 0.0):
            # The group could not be reached: it may still hold members, and
            # the leader stays UNREAPED, because its number is what the
            # group is identified by and the caller has to try again.
            return False
        ended = _wait_ended(process, BUDGETS.reap)
        if not ended:
            # The leader is not gone, or the ownership of it is lost: the
            # group cannot be said to be stopped, and the leader stays
            # UNREAPED so the caller can try again.
            return False
        if not _group_stopped(process, BUDGETS.reap):
            # The group still holds a member that RUNS: the signal went out,
            # and a member that could not be signalled is still there. The
            # leader stays UNREAPED - its number is what the group is
            # identified by - and the answer is not a stopped group.
            return False
        _reap_leader(process)
        return True
    if process.returncode is None:
        # The child is asked, and the backend asks the operating system
        # about it first: a child that died on its own is not signalled
        # again, and its number - which the operating system may have
        # handed to somebody else already - is not touched.
        backend.stop_child(process)
    # The child may be one this user cannot signal at all, and a wait for it
    # would block for ever. So it is waited for a bounded moment, and one
    # that is still alive is left to the caller.
    ended = _wait_gone(process, BUDGETS.reap)
    # A child that is GONE does not run any more, whoever reaped it: the
    # handle holds nothing that runs, and that is what the answer is
    # about. The ownership of its NUMBER is lost in the second case - and
    # the direct-child strategy owns no group, so there is nothing else
    # that the lost ownership could have left behind.
    return ended is not _Reaped.RUNNING


def left_running_of(error: BaseException) -> LeftRunning | None:
    """The child an error left running, if it left one.

    A run that ended in an exception owns its child until the child is
    gone, and the cleanup that ends it may not manage it: a child that
    changed its uid refuses the signal of the user that started it. Such
    a child is not lost - the error carries the handle, and this is how
    the caller gets it. The caller owns the child until it stops it with
    `stop_left_running`.

    `None` for an error that left nothing behind, and for every error that
    did not come out of a run.
    """
    handle = getattr(error, "left_running", None)
    return handle if isinstance(handle, LeftRunning) else None


def _attach(error: BaseException, name: str, value: object) -> None:
    """Put a value on the error that is travelling to the caller.

    The error travels unchanged - its type, its message and its traceback
    are the caller's own - and the value rides along on it. An error that
    does not take attributes is rare, and replacing the error the caller
    expects would be worse, so the value is said in a note instead of
    being lost.
    """
    try:
        setattr(error, name, value)
    except AttributeError:
        error.add_note(f"{name}: {value!r}")


def _spawn_failure(error: OSError, command: CommandSpec) -> SpawnFailed:
    """Classify a child that could not be started.

    A missing executable and a missing working directory are BOTH ENOENT,
    and they are different facts: the first is a name that does not exist,
    the second is a directory that does not. The operating system names the
    path it could not open, so that name is what tells the two apart - and
    a name that is neither of the two is not classified at all, because a
    guess is worse than saying "something else".

    The same goes for a permission failure: a command that cannot be
    executed is a permission failure, and a working directory that cannot be
    entered is not.
    """
    filename = error.filename
    if isinstance(error, FileNotFoundError):
        kind = (
            SpawnFailureKind.MISSING_EXECUTABLE
            if filename == command.argv[0]
            else SpawnFailureKind.OTHER
        )
    elif isinstance(error, PermissionError):
        kind = (
            SpawnFailureKind.PERMISSION_DENIED
            if filename in (None, command.argv[0])
            else SpawnFailureKind.OTHER
        )
    else:
        kind = SpawnFailureKind.OTHER
    return SpawnFailed(kind=kind, errno=error.errno, message=str(error))


def _supervise(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    *,
    cancelled: Cancellation | None,
    stdin: bytes | None,
) -> RawResult:
    """Own the child from its start to the end of the answer.

    The setup is INSIDE the loop's own try: a descriptor that would not
    register leaves the child started and the answer unfinished, and the
    caller of `run` has to be able to rely on the child being taken
    down even then.

    A CONTEXT EXIT IS ONE OF THE ENDINGS, not a way around them. An
    exception on the way out - a descriptor that would not register, a
    keyboard interrupt, a pipe that failed under the reader - ends the run
    through the SAME finalization every other ending ends through, while
    the pipes and the selector are still here: the cleanup is the one
    cleanup, in the one order, and the exception is what travels to the
    caller afterwards.
    """
    selector: selectors.BaseSelector | None = None
    out: _Pipe | None = None
    err: _Pipe | None = None
    try:
        selector = selectors.DefaultSelector()
        out = _Pipe(proc.stdout, policy.stdout_cap) if proc.stdout is not None else None
        err = _Pipe(proc.stderr, policy.stderr_cap) if proc.stderr is not None else None
        pipes = [pipe for pipe in (out, err) if pipe is not None]
        for pipe in pipes:
            selector.register(pipe.fd, selectors.EVENT_READ, pipe)
        feeder = (
            _Feeder(proc.stdin, stdin) if stdin is not None and proc.stdin is not None else None
        )
        if feeder is not None:
            selector.register(feeder.fd, selectors.EVENT_WRITE, feeder)
        reason = _wait(proc, policy, selector, pipes, feeder, cancelled)
        return _finalize(proc, policy, reason, selector, out, err)
    except BaseException as error:
        # The child was started and the run cannot answer for it. The run
        # ends in the ONE finalization, and a child that REFUSED the signal
        # is not lost: the handle travels with the error, and the caller
        # owns the child from then on. The error that propagates is the one
        # that broke the run - a `KeyboardInterrupt` stays a
        # `KeyboardInterrupt` - and a failure of the cleanup is reported
        # BESIDE it instead of over it.
        left, cleanup_error = _finalize_on_error(proc, policy, selector, out, err)
        if left is not None:
            _attach(error, "left_running", left)
        if cleanup_error is not None:
            _attach(error, "cleanup_error", cleanup_error)
        raise
    finally:
        if selector is not None:
            selector.close()


def _finalize(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    reason: _Reason,
    selector: selectors.BaseSelector | None,
    out: _Pipe | None,
    err: _Pipe | None,
) -> RawResult:
    """The ONE path every run ends in.

    A normal exit, a timeout, a cancellation, a byte cap that reached the
    child, a pipe that failed under the reader and a capture that never
    finished all end HERE, and they end in the same order: the child is
    stopped the way the strategy promised, the pipes are given their bounded
    window, the group that outlived the child is settled, and the leader is
    reaped last - while its number, and the group it leads, are still ours.

    A CONTEXT EXIT - an exception on the way out - ends here too: it is the
    same cleanup in the same order, and the exception travels to the caller
    afterwards. `_settle` is that cleanup, and this function is the answer
    it produces.

    The stops are IDEMPOTENT: a stop that finds nothing to stop is not a
    failure, so a path that settles the group twice - the deadline and then
    the capture that did not finish - is the same path twice and not a race.
    """
    left, complete, failed = _settle(
        proc, policy, finished=reason is _Reason.EXITED, selector=selector, out=out, err=err
    )
    pipes = [pipe for pipe in (out, err) if pipe is not None]
    # The child's own exit status - and the reaping of the leader. The
    # reaping happens HERE, after the cleanup: while the leader is
    # unreaped its pid, and the group it leads, are still ours. A handle
    # that was handed back keeps it that way: the number the group is
    # identified by is not released while the caller may have to stop it.
    code = _exit_status(proc, reason, left)
    return RawResult(
        outcome=_outcome(reason, complete, any(pipe.capped for pipe in pipes), failed),
        stdout=b"" if out is None else out.data(),
        stderr=b"" if err is None else err.data(),
        # A child we stopped did not choose an exit status: the `-9` the
        # operating system reports for a killed process is not its answer.
        returncode=code,
        # A child that refused the signal is still running, and it is the
        # caller's now - a run that hid it would be a promise the runner
        # cannot keep.
        left_running=left,
    )


def _settle(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    *,
    finished: bool,
    selector: selectors.BaseSelector | None,
    out: _Pipe | None,
    err: _Pipe | None,
) -> tuple[LeftRunning | None, bool, bool]:
    """The cleanup every run ends with: stop, drain, settle the group.

    `finished` says whether the CHILD ended on its own. A run that finished
    gets the strategy's drain grace - a descendant may still hold the pipe -
    and a run that was stopped gets nothing: it spent its budget, and the
    answer comes back on time.

    The order is the contract, and it is five steps: the child or the group
    is TERMINATED, the group is given the BOUNDED TERMINATION PERIOD, the
    captured output is DRAINED, the descendants that outlived the child are
    SETTLED, and the leader is REAPED - last, while its number, and the
    group it leads, are still ours.

    The child is stopped FIRST, so the pipes are held by a process that is
    going away, and the group that outlived the child is settled AFTER the
    drain, so the last bytes of a pipe that a descendant held are still ours
    to read.

    It returns what is still running (the child, or the group that outlived
    it, if the stop did not take), whether the capture finished, and whether
    a pipe failed under the reader.
    """
    pipes = [pipe for pipe in (out, err) if pipe is not None]
    left: LeftRunning | None = None
    window = 0.0
    if not finished:
        # WE stopped it. The child is stopped the way the strategy promised,
        # and a child that refused the signal is handed back instead of lost.
        left, window = _stop_and_reap(proc, policy.strategy)
    # The child is gone. A DESCENDANT may still hold the pipe, so the
    # readers are given a bounded chance to reach EOF.
    complete = _drain(selector, pipes, _grace(policy, finished))
    failed = any(pipe.failed for pipe in pipes)
    # The capture did not finish: the group that outlived the child is
    # settled, and a group that could not be stopped is the CALLER's - it
    # comes back with the handle, and its leader stays unreaped.
    if not complete:
        reached = _stop_the_rest(proc, policy, selector, pipes, _rest_grace(policy, finished))
        # A group that could not be REACHED is the caller's, and so is a
        # group that was reached and still holds a member that runs: the
        # signal went out, but the member that refused it is still there.
        #
        # A run that was STOPPED has asked that question already - the stop
        # and the reap of the leader are where it was asked - and it is not
        # asked twice: the cleanup has ONE window for it, and the bound the
        # library promises is the bound of one.
        if not reached:
            left = left or _hand_back(proc, policy.strategy)
        elif finished:
            if not _group_settled(proc, policy):
                left = left or _hand_back(proc, policy.strategy)
        elif left is not None and _stopped_now(proc, policy, window):
            # The handle came back from the FIRST attempt, and the SECOND
            # attempt reached the group: the handle may be STALE. A group
            # that is stopped now - the leader has ended and nothing runs in
            # it - is not the caller's to stop, so the handle is dropped and
            # the leader is reaped HERE, and it does not stay behind as a
            # zombie for the caller to clean up.
            left = None
            _reap_leader(proc)
    elif finished and isinstance(policy.strategy, OwnedProcessGroup):
        # The capture FINISHED, and the group this invocation owns may
        # still hold a member: a descendant that closed the pipes it
        # inherited and went on working belongs to this invocation, and a
        # group that outlives the run is a group nobody owns. So the group
        # is settled here as well - the leftover is asked to end, and a
        # group that could not be stopped comes back with the handle, and
        # its leader stays unreaped, because its number is what the group is
        # identified by.
        reached = _stop_the_rest(proc, policy, selector, pipes, _rest_grace(policy, finished))
        # A group that could not be REACHED is the caller's, and so is a
        # group that was reached and still holds a member that runs. The
        # second question is not asked when the first one already said no.
        if not reached or not _group_settled(proc, policy):
            left = left or _hand_back(proc, policy.strategy)
    return left, complete, failed


def _finalize_on_error(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    selector: selectors.BaseSelector | None,
    out: _Pipe | None,
    err: _Pipe | None,
) -> tuple[LeftRunning | None, BaseException | None]:
    """The ONE finalization, on the way out through an exception.

    An exception brought us here, and it is NOT swallowed: the caller sees
    it. But the child was started, and a child left running behind an
    exception is a process nobody owns any more - so it is stopped the way
    the strategy promised and reaped the same way, through the same
    cleanup every other ending uses.

    Two things can go wrong, and neither may hide the error that brought us
    here:

    - the child may REFUSE the signal, and then it is still running: the
      handle is the caller's now, and it travels with the error;
    - the cleanup itself may fail, and then that failure is reported
      beside the original error instead of over it.
    """
    try:
        left, _complete, _failed = _settle(
            proc, policy, finished=False, selector=selector, out=out, err=err
        )
        if left is None:
            # The leader is reaped here too, so it does not stay behind as a
            # zombie: a run we stopped carries no exit status, and the leader
            # is still ours until it is reaped. A leader that was handed
            # back is NOT reaped: its number keeps the group it led
            # reserved, and the group is what the caller still has to stop.
            _reap_leader(proc)
    except BaseException as failure:
        # The cleanup failed, so the child may still be running - and a live
        # child nobody holds is a process nobody can stop. It is handed back
        # with the error, and the failure of the cleanup is beside it.
        left = _recover(proc, policy.strategy)
        if left is None:
            # Nothing of this run is left running, so the leader is reaped:
            # a child that is GONE and not reaped stays behind as a zombie,
            # and a cleanup that failed is not a reason to leave one behind.
            with contextlib.suppress(OSError):
                _reap_leader(proc)
        return left, failure
    return left, None


def _recover(proc: subprocess.Popen[Any], strategy: object) -> LeftRunning | None:
    """What this run still owns, after a cleanup that failed.

    A leader that is GONE is not a group that is gone: the descendants of
    an owned group stay in it after the leader left it, and a group that
    outlives the run is a group nobody owns any more. So the group is asked
    to end ONE more time - hard, and while the leader is still ours - and
    the handle is handed back when the group could not be reached.

    The handle keeps the leader UNREAPED, and that is the point: an unreaped
    leader keeps its number, and the number is what the group it led is
    identified by. So the caller can still stop the group, and the group is
    not freed for somebody else while the caller holds it.

    The direct-child strategy owns no group: a child that is still running
    is the caller's, and one that is gone is nobody's.
    """
    if isinstance(strategy, OwnedProcessGroup):
        try:
            reached = _kill_group(proc, 0.0)
        except Exception:
            # The stop itself failed, so the group may still hold
            # processes - and the handle is the only thing left that can
            # stop them.
            reached = False
        if reached:
            # The group was reached, so the leader is asked about once
            # more: a leader that is gone is nobody's, and one that is
            # still there is the caller's. The leader is asked about
            # WITHOUT reaping it, because a reaped leader's number is what
            # the group is identified by - and the group is asked about
            # before that number is released.
            if _wait_ended(proc, BUDGETS.reap) and _group_stopped(proc, BUDGETS.reap):
                # The group is empty and the leader has ended: the leader
                # is reaped here, and its number is released. The answer of
                # the reap is not asked about - the ownership was proved a
                # moment ago, and a lost ownership in between is a race
                # nobody can win, not a fact to report.
                _wait_gone(proc, BUDGETS.reap)
                return None
            return _hand_back(proc, strategy)
        return _hand_back(proc, strategy)
    return _hand_back(proc, strategy) if _still_running(proc) else None


def _wait(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    selector: selectors.BaseSelector,
    pipes: list[_Pipe],
    feeder: _Feeder | None,
    cancelled: Cancellation | None,
) -> _Reason:
    """Wait for the child to end, and say why the wait ended.

    Returns why the run ended (the runner's own reason). The child is NOT
    stopped here: the stop belongs to the ONE finalization path every run
    ends in, so a timeout, a cancellation, a cap and a failed pipe are
    cleaned up the same way. The child's own exit status is NOT returned: a
    run we stopped carries no exit status, and a run that ended with the
    child has its status taken after the cleanup, when the leader is reaped.

    THE ORDER OF THE ANSWERS IS PART OF THE CONTRACT. The cancel flag
    names THIS run, so it wins over the deadline. The deadline wins over
    an exit the runner noticed AFTER the budget was gone: the runner
    cannot know when the child actually finished, and a run that used up
    its budget is not a run that finished inside it. Only an exit noticed
    INSIDE the budget is the child's own answer, and a run we stopped
    carries no exit status at all.
    """
    deadline = None if policy.timeout is None else _now() + policy.timeout
    try:
        while True:
            for key, _mask in selector.select(_timeout(deadline)):
                if feeder is not None and key.data is feeder:
                    feeder.write()
                    if feeder.done:
                        _unregister(selector, feeder.fd)
                        feeder.close()
                else:
                    _serve(selector, key)
            # The cancel flag and the deadline are asked BEFORE the child is
            # looked at. The child is not reaped when the exit is noticed,
            # and a reaped child's pid may be handed to another process - so
            # a signal sent after a reap can land on somebody else's work,
            # and a group kill can land on somebody else's group. While the
            # child is ours, its pid is ours too, and the signal goes out
            # while that is still true.
            if cancelled is not None and cancelled.is_set():
                return _Reason.CANCELLED
            if deadline is not None and _now() >= deadline:
                return _Reason.TIMED_OUT
            try:
                ended = _exited(proc)
            except ChildProcessError as error:
                # SOMEBODY ELSE REAPED THE LEADER. The question cannot be
                # asked any more - the child is gone, and the ownership of
                # its number is lost with it - so the group it led may be
                # another group's by now, and the library neither reaches
                # for it nor reports it as stopped. The run says so, and
                # the handle of the group comes back with the error.
                raise ChildProcessError(
                    "the child was reaped by another reaper: the library cannot "
                    "ask about it any more, and cannot prove that the group it "
                    "led is still its own"
                ) from error
            if ended:
                # The child is done, and it is NOT reaped: the leader keeps
                # its pid - and the group it leads - until the cleanup is
                # over, so the group kill cannot land on a stranger's group.
                return _Reason.EXITED
            if any(pipe.failed for pipe in pipes):
                # The pipe FAILED under the reader, so it cannot be read again.
                # The child may be writing to it right now, and a pipe nobody
                # reads blocks the writer for ever - so the capture failure
                # stops the child instead of waiting for a child that may never
                # finish. It is not a cap and not a timeout: it is its own fact.
                return _Reason.CAPTURE_FAILED
            if any(pipe.capped for pipe in pipes):
                # The cap is the point of this call: stop the child rather than
                # keep draining output nobody will read.
                return _Reason.CAPPED
    finally:
        # The writer goes out of the loop on EVERY way out of it, including
        # the ones that stopped the run: a write end left registered is a
        # descriptor the drain would then take for a pipe to read.
        _drop_feeder(selector, feeder)


def _drop_feeder(selector: selectors.BaseSelector, feeder: _Feeder | None) -> None:
    """Take the writer out of the loop and close it.

    The payload is written by the loop and not by a thread, so the writer
    has to be closed on every way out of the loop - a run that was stopped
    owns the write end too, and a descriptor left open is a descriptor the
    next run may inherit.
    """
    if feeder is None:
        return
    _unregister(selector, feeder.fd)
    feeder.close()


def _timeout(deadline: float | None) -> float:
    """How long the loop may wait for a pipe event.

    Never longer than one poll interval, so the deadline and the cancel flag
    are looked at often, and never past the deadline itself.
    """
    if deadline is None:
        return BUDGETS.poll
    return max(0.0, min(BUDGETS.poll, deadline - _now()))


def _exited(proc: subprocess.Popen[Any]) -> bool:
    """Has the child ended? WITHOUT reaping it.

    `Popen.poll()` reaps, and a reaped child's pid may be handed to another
    process - and the group it led may be handed to another group. The
    cleanup still has to settle that group, so the leader stays ours.

    The question itself is the operating system's, so the BACKEND asks it:
    the runner does not call the operating system for the answer to a
    question about a child.
    """
    return backend.exited(proc)


def _gone(proc: subprocess.Popen[Any]) -> bool:
    """Is the child gone? WITHOUT reaping it.

    The leader is reaped at the END of the run, after the group is settled:
    a reaped leader's number may be handed to another process, and the group
    it led may be handed to another group. So the question is asked without
    reaping, and the leader keeps its number until the cleanup is done.

    The question itself is the operating system's, so the BACKEND asks it.
    """
    return backend.gone(proc)


def _ours(proc: subprocess.Popen[Any]) -> bool:
    """Is the leader still our child, and does it still hold its number?

    A leader that is still waitable is a leader whose number is still ours,
    and the group it leads is ours with it. A leader we cannot ask about -
    one somebody else reaped, or one whose question failed - is a leader
    whose number may be somebody else's by now, and the group is left alone:
    reaching for it could stop a stranger's processes.

    The question itself is the operating system's, so the BACKEND asks it.
    """
    return backend.ours(proc)


def _exit_status(
    proc: subprocess.Popen[Any],
    reason: _Reason,
    left: LeftRunning | None = None,
) -> int | None:
    """The child's own exit status, and the reaping of the leader.

    A run we stopped carries no exit status: the child did not choose one.
    A run that ended with the child has its own status, and the leader is
    reaped HERE - after the pipes are drained and the group is settled,
    because an unreaped leader keeps its pid, and the group it leads,
    reserved.

    A HANDLE THAT WAS HANDED BACK changes both of those: the leader is NOT
    reaped - its number is what the group it led is identified by, and the
    caller may still have to stop that group - and the status is taken
    WITHOUT reaping it, so the run can report the end the child chose and
    still keep the number reserved.

    A status that somebody else took is an ERROR and not a zero, and the
    error is the one that travels: the handle comes back with it, because
    the group the handle stands for is still the caller's.
    """
    if left is not None:
        if reason is not _Reason.EXITED:
            return None
        child = backend.state(proc)
        if child is backend.ChildState.RUNNING:
            # The leader has not ended, and a run cannot report a status it
            # did not get. It cannot happen - the run ended with the child -
            # and it is said rather than papered over with a zero.
            raise RuntimeError("the child has not ended, and has no exit status to report")
        if child is backend.ChildState.UNKNOWN:
            # Somebody else reaped the leader: the status is not ours to
            # know, and the run cannot say how the child ended. The handle
            # is not lost because of that - the group it stands for is
            # still the caller's, and the error carries it.
            if proc.returncode is None:
                proc.returncode = _DEAD
            raise ChildProcessError(
                "the exit status of the child was taken by another reaper: "
                "the run cannot say how the child ended"
            )
        try:
            code = backend.status(proc)
        except ChildProcessError as error:
            # The leader was reaped between the question above and this
            # one: the same fact, asked twice.
            if proc.returncode is None:
                proc.returncode = _DEAD
            raise ChildProcessError(
                "the exit status of the child was taken by another reaper: "
                "the run cannot say how the child ended"
            ) from error
        proc.returncode = code
        return code
    if reason is not _Reason.EXITED:
        # The run carries no exit status, but the leader is still reaped,
        # so it does not stay behind as a zombie.
        _reap_leader(proc)
        return None
    return _take_status(proc)


def _take_status(proc: subprocess.Popen[Any]) -> int:
    """The child's own exit status, taken from the operating system.

    `Popen.wait()` and `Popen.poll()` are NOT used for this. When the child
    has been reaped by somebody else, CPython turns the `ECHILD` into the
    status 0 - so a command that failed would be reported as a command that
    succeeded. The status is taken with `waitpid` instead, and a child that
    is not ours any more is an ERROR and not a zero: the run cannot say how
    the child ended, and it says that rather than making a guess up.

    The leader is reaped HERE, after the pipes are drained and the group is
    settled - an unreaped leader keeps its pid, and the group it leads,
    reserved.
    """
    while True:
        try:
            _, status = os.waitpid(proc.pid, 0)
            break
        except InterruptedError:
            # The question was interrupted, not answered: ask it again.
            continue
        except ChildProcessError as error:
            # The child is not ours any more: it is dead, and its status is
            # not ours to know. The process is told that it is dead - the
            # word CPython uses - so that it does not leave a warning about
            # a child that is still running behind it.
            if proc.returncode is None:
                proc.returncode = _DEAD
            raise ChildProcessError(
                "the exit status of the child was taken by another reaper: "
                "the run cannot say how the child ended"
            ) from error
    code = _decode(status)
    if code is None:
        raise RuntimeError("the child ended in a way the runner cannot report")
    # The process is told what happened, so that a later `poll` or `wait`
    # does not go looking for a status that is already ours.
    proc.returncode = code
    return code


def _decode(status: int) -> int | None:
    """The exit code of a child, the way a shell reads it.

    A child that ended on its own has a code, and a child that was killed
    has the number of the signal, negated - the same answer `Popen` gives.
    None for a status the runner cannot name: a child that stopped or
    continued is not a child that ended, and there is no code to report.
    """
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return -os.WTERMSIG(status)
    return None


def _reap_leader(proc: subprocess.Popen[Any]) -> None:
    """Reap the leader, if it is gone.

    A child that is still running is the CALLER's: it was handed back, and
    the caller ends it. One that is gone is reaped here, so it does not
    stay behind as a zombie - with `waitpid`, and not with `Popen.wait()`,
    which would turn a child that somebody else reaped into the status 0.

    A leader that somebody ELSE reaped is not ours to reap, and its status
    is not ours to know: it is gone, and the process is told so, so that it
    does not leave a warning about a child that is still running behind it.
    """
    state = backend.state(proc)
    if state is backend.ChildState.RUNNING:
        return
    if state is backend.ChildState.UNKNOWN:
        # Somebody else reaped it: it is gone, and its status is not ours to
        # know.
        if proc.returncode is None:
            proc.returncode = _DEAD
        return
    while True:
        try:
            _, status = os.waitpid(proc.pid, 0)
            break
        except InterruptedError:
            continue
        except ChildProcessError:
            # Somebody else reaped it: it is gone, and its status is not
            # ours to know.
            if proc.returncode is None:
                proc.returncode = _DEAD
            return
    code = _decode(status)
    if code is not None:
        proc.returncode = code


def _drain(selector: selectors.BaseSelector | None, pipes: list[_Pipe], seconds: float) -> bool:
    """Read the pipes for `seconds`. True when every one of them reached EOF.

    A pipe that a descendant holds open never reaches EOF, and the wait has
    to end at some moment: that is what turns "waits for ever" into "waits a
    moment".

    A selector that could not be made is no selector at all: there is no
    loop to read with, and there are no pipes to read - the pipes are made
    after the selector - so the capture is empty and there is nothing to
    wait for.
    """
    if selector is None:
        return not pipes
    stop = _now() + seconds
    while True:
        if all(pipe.done for pipe in pipes):
            break
        remaining = max(0.0, stop - _now())
        for key, _mask in selector.select(remaining):
            _serve(selector, key)
        if remaining <= 0:
            break
    return all(pipe.eof for pipe in pipes)


def _stop_the_rest(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    selector: selectors.BaseSelector | None,
    pipes: list[_Pipe],
    grace: float,
) -> bool:
    """The capture did not finish: stop what this run still owns.

    The group strategy stops the OWNED group, so a descendant that held the
    pipe does not outlive the run that started it - the same promise the
    deadline keeps. The direct-child strategy never signals a group: the
    descendant keeps running, and only the read ends are closed here.

    `grace` is what THIS contact with the group is given, and it is not
    always the strategy's grace: a group that was already asked to end and
    already waited out its grace is not asked again, and a second window
    would spend the cleanup budget twice.

    It says whether the GROUP was reached: a group that could not be
    stopped may still hold members, and the caller has to hear about that
    rather than believe the cleanup finished.
    """
    if isinstance(policy.strategy, OwnedProcessGroup):
        if not backend.group_alive(proc):
            # Nothing of ours is RUNNING in the group: there is nothing to
            # stop, and nothing left running either. The grace is not paid
            # for a group that is not there - a run that ends cleanly does
            # not wait for a group that has nothing in it.
            _drain(selector, pipes, BUDGETS.tail)
            return True
        reached = _kill_group(proc, grace)
        _drain(selector, pipes, BUDGETS.tail)
        return reached
    _drain(selector, pipes, 0.0)
    return True


def _rest_grace(policy: ProcessPolicy, finished: bool) -> float:
    """The grace the contact with the group that outlived the child gets.

    A run that FINISHED on its own has not touched the group at all: the
    child ended by itself, and the descendant that outlived it - the one
    that still holds the pipe - is exactly what the grace is for. So the
    first contact gets the whole window, and the leader's exit does not
    shorten it.

    A run that was STOPPED already gave the group its window: the child was
    asked to end, the grace was waited out, and the survivors were killed.
    The second contact is therefore the HARD STOP - a second window would
    push the answer past the budget the run promised.
    """
    if not finished or not isinstance(policy.strategy, OwnedProcessGroup):
        return 0.0
    return BUDGETS.terminate_grace


def _stop(proc: subprocess.Popen[Any], strategy: object) -> bool:
    """Stop the child the way the strategy promised.

    The group strategy signals the OWNED group - the child leads a session it
    was given for exactly this - and falls back to the single process when
    the group is already gone. The direct-child strategy signals the direct
    child ONLY: `killpg` is never called, because a group it did not create
    belongs to somebody else.

    The owned group gets the strategy's grace, and the grace is the GROUP's:
    the window belongs to the members that are still working, and the leader
    ending in the first millisecond does not shorten it.

    It says whether the TARGET was REACHED: the group for the group
    strategy, the child for the direct child. The answer is about THAT and
    not about the leader: a leader that ended is not a group that ended,
    and a leader that is gone says nothing about the members that are still
    working in the group it led.
    """
    if isinstance(strategy, OwnedProcessGroup):
        return _kill_group(proc, BUDGETS.terminate_grace)
    return backend.stop_child(proc)


def _kill_group(proc: subprocess.Popen[Any], grace: float) -> bool:
    """Kill the group this invocation owns, and only that one.

    The group is the child's own: it was given a fresh session for exactly
    this reason, so the group id is the child's pid. And the group id is
    the child's pid only while the child is still OURS: an unreaped leader
    keeps its number, and the group it leads with it. So the ownership is
    PROVED before the signal goes out, and a leader we cannot ask about is
    a leader whose number may be somebody else's by now - the group is then
    left alone, because reaching for it could stop a stranger's processes.

    A descendant that stayed in the group dies with it; one that left it on
    its own is not reached, because a group kill is not a containment
    mechanism.

    The group is asked to END FIRST and killed after the grace, so a child
    that can shut itself down cleanly is allowed to. The grace is bounded,
    so the escalation cannot run for ever.

    The grace is the GROUP's window and not the leader's: the whole window
    passes, whatever the leader does, because the descendant that is shutting
    itself down is what the grace is for. A grace of zero is the hard stop.

    It says whether the GROUP was reached: False when the ownership could
    not be proved or the signal was refused, and the group may still hold
    processes. The answer is what decides whether the group may be left
    alone or whether it has to be handed back to the caller.
    """
    return backend.stop_group(proc, grace)


def _still_running(proc: subprocess.Popen[Any]) -> bool:
    """Is the child still alive? The question is asked without reaping it."""
    return not _gone(proc)


def _hand_back(proc: subprocess.Popen[Any], strategy: object) -> LeftRunning:
    """What is still running, and the caller's now.

    The handle is the invocation's ownership of what it could not stop: the
    child, or the GROUP that outlived it. A leader that has ended is not a
    group that has ended, and the handle says which of the two it stands
    for - so a caller knows whether it has a process to end or a group to
    settle.
    """
    child = backend.state(proc)
    # Somebody else reaped the leader: it is gone, and the process is told
    # so, so that it does not leave a warning about a child that is still
    # running behind it.
    if child is backend.ChildState.UNKNOWN and proc.returncode is None:
        proc.returncode = _DEAD
    return LeftRunning(
        _process=proc,
        _owns_group=isinstance(strategy, OwnedProcessGroup),
        _leader_finished=child is not backend.ChildState.RUNNING,
    )


def _wait_gone(proc: subprocess.Popen[Any], timeout: float) -> _Reaped:
    """Wait for the child to end, and take its status.

    The status is taken with `waitpid` and not with `Popen.wait()`: when the
    child has been reaped by somebody else, CPython turns the `ECHILD` into
    the status 0, and the runner hands out no status it did not get.

    THE THREE ANSWERS ARE THREE FACTS, and they are not one answer with a
    flag on it. `ECHILD` means the child is not ours any more - somebody
    else reaped it - and the child itself is gone; but the OWNERSHIP of its
    number is lost with it, so this answer says nothing about a group that
    may still be there. The group is asked about apart, by the stop that
    reached it, and a group that could not be stopped is never called
    stopped because a leader ended - or because a leader was reaped by
    somebody else.

    A question that could not be answered is not an answer: `ECHILD` is
    the child being gone AND the ownership being lost, and the two are
    told apart by the state they leave the library in.
    """
    stop = _now() + timeout
    while True:
        try:
            pid, status = os.waitpid(proc.pid, os.WNOHANG)
        except InterruptedError:
            continue
        except ChildProcessError:
            # Somebody else reaped it: it is gone, and its status is not
            # ours to know - and the ownership of its number is lost with
            # it. The child does not run any more; the group it led may
            # still be there, and it is not ours to prove.
            if proc.returncode is None:
                proc.returncode = _DEAD
            return _Reaped.LOST
        if pid == proc.pid:
            code = _decode(status)
            if code is not None:
                proc.returncode = code
            return _Reaped.OURS
        if _now() >= stop:
            return _Reaped.RUNNING
        time.sleep(0.001)


def _wait_ended(proc: subprocess.Popen[Any], timeout: float) -> bool:
    """Wait for the child to END, WITHOUT reaping it.

    The question is asked with `waitid(WNOWAIT)`: the leader stays a zombie
    that keeps its number - and the group it leads - reserved. That is what
    the group needs: a leader that is reaped releases the number the group
    is identified by, and a group that may still hold members has to keep
    it.

    A QUESTION THAT CANNOT BE ANSWERED IS NOT AN ANSWER. Somebody else
    reaped the leader, so the library cannot ask about it any more - and the
    answer is False: the child is not running, but the group it led is not
    ours to prove, and "the group is stopped" is not a thing anybody may
    say out of a lost ownership.
    """
    stop = _now() + timeout
    while True:
        try:
            if backend.exited(proc):
                return True
        except ChildProcessError:
            # Somebody else reaped it: it is gone, and the ownership of its
            # number is lost with it. It is not running any more, and the
            # group it led is not ours to prove - so the group is not
            # reported as stopped.
            return False
        if _now() >= stop:
            return False
        time.sleep(0.001)


def _stop_and_reap(
    proc: subprocess.Popen[Any], strategy: object
) -> tuple[LeftRunning | None, float]:
    """Stop the child, and hand it back when the stop did not take.

    A child that refused the signal is still running, and a child nobody
    holds is a child nobody can stop. So it is handed back - with the process
    and the ownership of its group - instead of being lost behind a result
    that says the deadline stopped it.

    A GROUP that could not be stopped is handed back as well, and that is a
    different fact from a leader that is still running: the leader may be
    gone - it took the signal and ended - while the members that stayed in
    the group are not. The end of the leader is not the end of the group, so
    the group is asked about, and a group that could not be stopped comes
    back with its leader UNREAPED: the number of the leader is what the
    group is identified by, and a group that outlives the run is a group
    nobody owns.

    It returns the HANDLE - None when nothing is left running - and the
    window the cleanup still has for the LAST question about the group. A
    group that was never asked about still has the whole reap window: the
    cleanup may ask again, and the answer may say the handle is stale. A
    group that WAS asked about has none: the question was asked, and the
    window that asked it is gone.
    """
    reached = _stop(proc, strategy)
    if isinstance(strategy, OwnedProcessGroup):
        if not reached:
            # The group may still hold members: the handle comes back, and
            # the leader stays unreaped - its number is what the group is
            # identified by, and the caller has to be able to stop it.
            #
            # The group has NOT been asked about yet, so the reap window is
            # still there: the cleanup may ask about the group once more,
            # and a group that is stopped by then does not need the caller
            # to stop it again.
            return _hand_back(proc, strategy), BUDGETS.reap
        if _reap(proc, strategy):
            return None, 0.0
        return _hand_back(proc, strategy), 0.0
    # The direct child is ASKED once and never waited for: a child that died
    # anyway is gone, and one that is still there is the caller's.
    if _reap(proc, strategy):
        return None, 0.0
    return _hand_back(proc, strategy), 0.0


def _reap(proc: subprocess.Popen[Any], strategy: object) -> bool:
    """Is the stopped child GONE? - only where waiting for it is allowed.

    True when the child is gone, False when it is still running: the answer
    decides whether the child is handed back to the caller.

    The leader is NOT reaped here: it is reaped at the end of the run, after
    the group is settled, because a reaped leader's number may be handed to
    somebody else, and the group it leads may be handed to another group.

    The group strategy owns the group it stopped: the child leads the
    session this invocation created, it has this user's uid, and the signal
    was ours to deliver. So a bounded wait for it to be gone is ours too.

    THE ANSWER IS ABOUT THE LEADER, AND NOT ABOUT THE GROUP. The two are
    asked apart on purpose: a leader that is gone is not a group that is
    gone, and a group that still holds a member that runs is handed back
    even when its leader ended on the first signal. The group is asked
    about AFTER the leader is gone, because a member that is only waiting
    to be reaped is not a member that is still running.

    The direct-child strategy may NOT wait: its promise is that the deadline
    ends the WAITING and that nothing after it pushes the answer past that
    moment. A child this user cannot signal - a `sudo` that changed the
    uid - stays alive, and waiting for it would add a second the caller
    never asked for. The child is ASKED instead, without ever blocking: one
    that died anyway is gone, and one that did not is left to the caller,
    who still owns it.
    """
    if not isinstance(strategy, OwnedProcessGroup):
        # ASKED, never waited for: one question, and no sleeping. The child
        # is asked once, and the answer is the answer at that moment.
        return _gone(proc)
    stop = _now() + BUDGETS.reap
    # The group is asked about AFTER the leader is gone, and the question
    # takes TWO looks and a hard stop between them: the room for them is
    # taken out of the window the leader is given, so the whole stage still
    # fits in the reap window.
    reserve = 3 * _GROUP_TICK
    while True:
        if _gone(proc):
            break
        if _now() >= stop - reserve:
            return False
        time.sleep(0.001)
    # The leader is gone, and the GROUP is a different question: the members
    # that stayed in it may still be running - a member that changed its
    # credentials refuses the signal - and the end of the leader says
    # nothing about them. So the group is asked about apart, and it is given
    # what is left of the window to empty itself.
    return _group_stopped(proc, max(0.0, stop - _now()))


def _grace(policy: ProcessPolicy, finished: bool) -> float:
    """How long the readers may take to reach EOF once the child is gone.

    A run we stopped has spent its deadline, so its readers are closed at
    once: the answer comes back on time. A run that finished on its own gets
    the strategy's own drain grace, or the runner's bounded settle when the
    strategy has none.

    The window is a budget of its own, and it is the one thing that may
    answer after the deadline: the deadline bounds the CHILD, and the
    capture is what is left over.
    """
    if not finished:
        return 0.0
    if isinstance(policy.strategy, OwnedProcessGroup):
        return policy.strategy.drain_grace or 0.0
    return BUDGETS.settle


def _outcome(reason: _Reason, complete: bool, capped: bool, failed: bool) -> Outcome:
    """The one closed vocabulary, decided by what actually happened.

    A run we stopped says WHICH of the four stopped it. A child that
    finished on its own is `Exited` - unless its output hit the cap, which
    is `Capped` whatever the child did afterwards, or the capture did not
    finish, which is `IncompleteCapture`, or the pipe failed under the
    reader, which is `CaptureFailed`.

    A failed pipe outranks a cap: once the pipe cannot be read there is no
    knowing how much of the output there was, so calling it a cap would be
    a guess about a limit that may never have been reached.
    """
    if reason is _Reason.CANCELLED:
        return Cancelled()
    if reason is _Reason.TIMED_OUT:
        return TimedOut()
    if reason is _Reason.CAPTURE_FAILED or failed:
        return CaptureFailed()
    if reason is _Reason.CAPPED or capped:
        return Capped()
    if not complete:
        return IncompleteCapture()
    return Exited()


def _serve(selector: selectors.BaseSelector, key: selectors.SelectorKey) -> None:
    """Take what a pipe has, and let it go when it has nothing more.

    A pipe at EOF stays readable for ever, so it is taken OUT of the loop
    once it is done: a descriptor that always says "readable" would spin
    the loop while the rest of the run is waiting for something else.
    """
    pipe = key.data
    pipe.read()
    if pipe.done:
        _unregister(selector, pipe.fd)


def _unregister(selector: selectors.BaseSelector, fd: int) -> None:
    """Take a descriptor out of the loop; it is closed by its owner."""
    with contextlib.suppress(KeyError, OSError, ValueError):
        selector.unregister(fd)


def _close(proc: subprocess.Popen[Any]) -> None:
    """Close every pipe the run opened.

    The pipes are closed by the objects that own them, so a descriptor is
    closed exactly once, and none of them is left open when the answer is
    returned.
    """
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.close()


class _Pipe:
    """One captured pipe: read it without blocking, keep at most the cap.

    The cap is applied WHILE the pipe is read: the reader keeps draining
    what does not fit, so a child that writes more than the cap is not
    blocked on a full pipe and the run's memory stays bounded by the cap.
    """

    def __init__(self, stream: Any, cap: int | None) -> None:
        self._stream = stream
        self._fd = stream.fileno()
        # Non-blocking, so a read never waits for a writer that will not come.
        os.set_blocking(self._fd, False)
        self._cap = cap
        self._chunks: list[bytes] = []
        self.size = 0
        self.capped = False
        self.failed = False
        self.eof = False

    @property
    def fd(self) -> int:
        return self._fd

    @property
    def done(self) -> bool:
        """Nothing more will come from this pipe."""
        return self.eof or self.failed

    def read(self) -> None:
        """Take whatever is waiting, without ever blocking."""
        try:
            chunk = _read_chunk(self._fd)
        except OSError:
            # A READ ERROR is not a cap and not an EOF: the pipe failed under
            # us. The capture is incomplete because of that, and never
            # because a limit was reached.
            self.failed = True
            return
        if chunk is None:
            return
        if not chunk:
            self.eof = True
            return
        self._keep(chunk)

    def _keep(self, chunk: bytes) -> None:
        if self._cap is None:
            self._chunks.append(chunk)
            self.size += len(chunk)
            return
        room = self._cap - self.size
        if room <= 0:
            self.capped = True
            return
        self._chunks.append(chunk[:room])
        self.size += min(len(chunk), room)
        if len(chunk) > room:
            self.capped = True

    def data(self) -> bytes:
        """The bytes that were kept."""
        return b"".join(self._chunks)


def _read_chunk(fd: int) -> bytes | None:
    """Read once. `None` when nothing was ready, empty at EOF.

    An operating-system refusal is raised, not swallowed: the caller has to
    tell a failed pipe from an empty one.
    """
    try:
        return os.read(fd, _CHUNK)
    except BlockingIOError:
        return None


class _Feeder:
    """Write the payload to the child's stdin, without blocking the loop.

    The write is part of the same loop that reads the output, so a child
    that reads late cannot deadlock the run, and a child that never reads
    cannot leave a thread behind: the loop simply stops writing when the
    child is gone.
    """

    def __init__(self, stream: Any, payload: bytes) -> None:
        self._stream = stream
        self._fd = stream.fileno()
        os.set_blocking(self._fd, False)
        self._payload = payload
        self._offset = 0
        self.done = False

    @property
    def fd(self) -> int:
        return self._fd

    def write(self) -> None:
        """Write ONE chunk of the payload, and give the loop its turn back.

        One chunk, and not the whole payload: a child that reads the payload
        as fast as it arrives would otherwise keep the runner inside this
        call for the whole transfer, and the deadline and the cancel flag
        are looked at BETWEEN the chunks - in the loop, and not here. A run
        that used up its budget must be able to end it.
        """
        if self.done:
            return
        if self._offset >= len(self._payload):
            self.done = True
            return
        try:
            written = _write_chunk(self._fd, self._payload[self._offset : self._offset + _CHUNK])
        except BlockingIOError:
            # The pipe is full: the child will read it, and the loop comes
            # back when the pipe is writable again.
            return
        except OSError:
            # The child is gone and will never read it: its choice, and
            # not a reason to fail the run.
            self.done = True
            return
        self._offset += written
        if self._offset >= len(self._payload):
            self.done = True

    def close(self) -> None:
        """Close the write end, so the child sees the end of the payload."""
        with contextlib.suppress(OSError, ValueError):
            self._stream.close()


def _write_chunk(fd: int, data: bytes) -> int:
    """Write once. The refusals are raised, not swallowed.

    A full pipe and a broken one are different facts, and the caller has to
    tell them apart: the first is a child that is slow, the second is a
    child that is gone.
    """
    return os.write(fd, data)
