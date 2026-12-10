"""The one way to start and supervise a child process.

THIS MODULE IS THE COMPOSITION, and not the machinery. It starts the child,
owns the wait loop, and hands the run to the lifecycle - which is where the
child is stopped, the output is drained, the group is settled and the
leader is reaped. The capture - the pipes, the payload, the byte cap - is
in `capture.py`, and the questions about the operating system are in
`backend.py`. One thing in one place, and the places do not reach into each
other: the backend answers, the lifecycle decides, and this module is the
one that puts them together.

THE GUARANTEES ARE WRITTEN DOWN ONCE. The reasoning is in ADR 0010, the
guarantees and the limits a caller may rely on are in the README, and the
docstring of a function says the contract of that function. This module
says how it works, and not a second copy of why.

ONE THREAD OWNS EVERY DESCRIPTOR. The runner multiplexes the child's pipes
with `selectors.DefaultSelector` instead of running a reader thread and a
writer thread per stream. One loop owns the descriptors, so there is
nothing to leak: when `run` returns, every descriptor is closed and no
thread outlives the call.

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

THE HANDLE IS ASKED IN ITS OWN STATES. The caller may ask twice - the stop
did not take, and it is asked again - and the handle says in one closed set
of states what it holds NOW: a child that runs, a leader that runs, a group
that outlived its leader, an ownership that was lost, or a thing the library
reaped. A handle whose ownership was lost is never signalled again: the
number may be somebody else's by now.

THE WRITER LEAVES THE LOOP BEFORE THE CLEANUP. The payload is written by
the same loop that reads the output, and the writer is taken out of the
selector and closed on every way out of the wait: the cleanup that follows
reads the PIPES, and a writer is not a pipe - it has a `write` and no
`read` - so it is gone before the drain can see it.

THE HOST HAS A PRECONDITION, AND IT IS CHECKED. The proof of the ownership
of the group rests on the leader being waitable as our child, and a process
that set SIGCHLD to SIG_IGN has its children reaped by the kernel: the
leader is not waitable and the ownership cannot be proved. Such a host is
REFUSED before the child is started, and the refusal says why. The other
two ways of losing that proof - SA_NOCLDWAIT and a reaper of the caller's
own - cannot be seen from Python, and they are PRECONDITIONS of the calling
process: the run does not pretend to have refused a host it cannot
recognise, and it does not report a cleanup that finished when the
ownership is lost anyway.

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
import selectors
import subprocess
from typing import Any

from . import backend, capture, lifecycle
from .backend import UnsupportedHost
from .budgets import BUDGETS
from .capture import Feeder, Pipe
from .command import CommandSpec
from .result import (
    Cancelled,
    Capped,
    CaptureFailed,
    Exited,
    HandleState,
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
    ProcessPolicy,
    StreamMode,
)

__all__ = ["left_running_of", "run", "stop_left_running"]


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


def run(
    command: CommandSpec,
    policy: ProcessPolicy,
    *,
    cancelled: Cancellation | None = None,
    stdin: bytes | None = None,
    inherit_stdin: bool = False,
) -> RawResult:
    """Run `command` under `policy`, and say how it ended.

    `cancelled` is the per-inocation cancel flag and `stdin` is the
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
        capture.close_streams(proc)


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

    THE GROUP IS SIGNalled only when this invocation created it. A group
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

    THE HANDLE MAY BE ASKED TWICE, and the answer follows the state it is
    in: a handle the library already reaped is an idempotent success, a
    handle whose ownership was lost is never signalled again, and a handle
    that still holds something is stopped once more. The state is the one
    fact both calls agree on, and it is kept in the handle - not in a set of
    flags that may contradict each other.

    AND THE HANDLE IS STOPPED BY ONE THREAD AT A TIME. The whole stop - the
    question about the leader, the signal, the wait and the reaping - runs
    under the lock the handle carries, so two threads that stop the same
    handle cannot interleave: the second one finds the state the first one
    left. That matters because the number the group is identified by is
    FREED by the reaping: a second thread that signalled the group after
    the first one reaped the leader could signal a group that is somebody
    else's by now. A reaper outside the library is a different thing, and
    it stays a precondition of the caller.
    """
    # The handle is CLOSED: the process and the state of what is left are
    # the library's, and the caller gets the one operation. Reading them
    # here is the package reading its own state, not the caller being given
    # the process to manage.
    with child._lock:
        state = child._state
        if state is HandleState.REAPED:
            # Everything the handle held is gone, and the library reaped
            # it: asking again changes nothing.
            return True
        if state is HandleState.LOST_GROUP:
            # The ownership of the number was lost: the group may be
            # another group's by now, so it is not reached for, and nothing
            # is reported as stopped. The library cannot prove anything
            # about a number it does not own.
            return False
        if state is HandleState.LOST_CHILD:
            # The direct child was reaped by somebody else: it does not run
            # any more, and the strategy owns no group behind it. Nothing of
            # the invocation runs, and the answer is the same one the first
            # call gave.
            return True
        if state in (HandleState.LEADER, HandleState.GROUP, HandleState.UNPROVEN):
            return _stop_the_group(child)
        return _stop_the_child(child)


def _stop_the_group(child: LeftRunning) -> bool:
    """Stop the group the handle stands for, and say whether it is gone.

    The group is asked to end - hard, without a grace: the caller has
    already waited for the graceful one, and a second window would spend
    the budget twice.

    The answer is about the GROUP and not about the leader: a leader that
    ended is not a group that ended, and the group is asked about apart. A
    group that could not be reached, or that still holds a member that runs,
    is NOT a stopped group, and the handle keeps the leader unreaped so the
    caller can try again.
    """
    process = child._process
    state = backend.state(process)
    if state is backend.ChildState.LOST:
        # The leader is not waitable as our child any more: it was reaped -
        # by an earlier call of this one, or by somebody else - and its
        # number may be somebody else's by now. The group is not ours to
        # signal, and the library cannot say anything about it either: the
        # number the group is identified by may name another group by now,
        # so no question about it has our answer in it.
        #
        # So the answer is NOT a stopped group. A lost ownership is not a
        # cleanup that finished, and it is not a group that is gone: the two
        # are different facts, and the library reports the one it can prove.
        # The caller that has to know may look at the group itself - the
        # number the handle exposes is the group's own id - but the library
        # does not dress a lost ownership up as a finished cleanup.
        child._state = HandleState.LOST_GROUP
        return False
    if state is backend.ChildState.UNKNOWN:
        # The QUESTION failed: the leader may be running and it may be gone,
        # and the ownership of its number is UNPROVEN rather than lost. No
        # signal goes out on a guess - reaching for a number that may be
        # somebody else's now could stop a stranger - and the handle is NOT
        # frozen as lost: the question may be answered next time, and the
        # caller may ask again.
        child._state = HandleState.UNPROVEN
        return False
    if not lifecycle.kill_group(process, 0.0):
        # The group could not be reached: it may still hold members, and
        # the leader stays UNREAPED, because its number is what the group
        # is identified by and the caller has to try again.
        child._state = _group_state(process)
        return False
    if not lifecycle.wait_ended(process, BUDGETS.reap):
        # The leader is not gone, or the ownership of it is lost: the
        # group cannot be said to be stopped, and the leader stays
        # UNREAPED so the caller can try again.
        child._state = _group_state(process)
        return False
    if not lifecycle.group_stopped(process, BUDGETS.reap):
        # The group still holds a member that RUNS: the signal went out,
        # and a member that could not be signalled is still there. The
        # leader stays UNREAPED - its number is what the group is
        # identified by - and the answer is not a stopped group.
        child._state = HandleState.GROUP
        return False
    lifecycle.reap_leader(process)
    child._state = HandleState.REAPED
    return True


def _group_state(process: subprocess.Popen[Any]) -> HandleState:
    """What the handle holds now, after the leader was asked about.

    The leader that ended makes the GROUP what is left; a leader that
    cannot be asked about any more makes the ownership LOST; a leader that
    still runs is the LEADER. The three are different facts, and the caller
    acts on them differently.
    """
    child = backend.state(process)
    if child is backend.ChildState.LOST:
        # Somebody else reaped it: the ownership of the number is lost, and
        # nothing may be signalled any more.
        return HandleState.LOST_GROUP
    if child is backend.ChildState.RUNNING:
        return HandleState.LEADER
    if child is backend.ChildState.UNKNOWN:
        # The question FAILED: the ownership is unproven rather than lost,
        # and the handle says so - the caller may ask again.
        return HandleState.UNPROVEN
    # The leader ENDED: the group is what is left.
    return HandleState.GROUP


def _stop_the_child(child: LeftRunning) -> bool:
    """Stop the direct child the handle holds, and say whether it is gone.

    The child is asked about before it is signalled: a child that died on
    its own is not signalled again, and a child somebody else reaped is not
    signalled at all - its number may belong to somebody else by now.
    """
    process = child._process
    if process.returncode is None:
        # The child is asked, and the backend asks the operating system
        # about it first: a child that died on its own is not signalled
        # again, and its number - which the operating system may have
        # handed to somebody else already - is not touched.
        backend.stop_child(process)
    # The child may be one this user cannot signal at all, and a wait for it
    # would block for ever. So it is waited for a bounded moment, and one
    # that is still alive is left to the caller.
    ended = lifecycle.wait_gone(process, BUDGETS.reap)
    if ended is lifecycle.Reaped.RUNNING:
        child._state = HandleState.CHILD
        return False
    if ended is lifecycle.Reaped.LOST:
        # Somebody else reaped it: the child does not run any more, and the
        # strategy owns no group behind it - so nothing of the invocation
        # runs, and the answer is the one the first call gave.
        child._state = HandleState.LOST_CHILD
        return True
    child._state = HandleState.REAPED
    return True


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
    executed is a permission failure, and a working directory that cannot
    be entered is not.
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
    out: Pipe | None = None
    err: Pipe | None = None
    try:
        selector = selectors.DefaultSelector()
        out = capture.Pipe(proc.stdout, policy.stdout_cap) if proc.stdout is not None else None
        err = capture.Pipe(proc.stderr, policy.stderr_cap) if proc.stderr is not None else None
        pipes = [pipe for pipe in (out, err) if pipe is not None]
        for pipe in pipes:
            selector.register(pipe.fd, selectors.EVENT_READ, pipe)
        feeder = (
            capture.Feeder(proc.stdin, stdin)
            if stdin is not None and proc.stdin is not None
            else None
        )
        if feeder is not None:
            selector.register(feeder.fd, selectors.EVENT_WRITE, feeder)
        try:
            reason = _wait(proc, policy, selector, pipes, feeder, cancelled)
        finally:
            # The writer goes out of the loop BEFORE anything else happens,
            # on EVERY way out of the wait: the cleanup that follows reads
            # the pipes, and the writer is not a pipe - it has a `write` and
            # no `read` - so it is taken out of the selector and closed
            # before the drain can see it.
            _drop_feeder(selector, feeder)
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
    out: Pipe | None,
    err: Pipe | None,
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
    afterwards.

    The stops are IDEMPOTENT: a stop that finds nothing to stop is not a
    failure, so a path that settles the group twice - the deadline and then
    the capture that did not finish - is the same path twice and not a race.
    """
    finished = reason is _Reason.EXITED
    left, complete, failed = lifecycle.settle(
        proc, policy, finished=finished, selector=selector, pipes=[p for p in (out, err) if p]
    )
    pipes = [pipe for pipe in (out, err) if pipe is not None]
    # The child's own exit status - and the reaping of the leader. The
    # reaping happens HERE, after the cleanup: while the leader is
    # unreaped its pid, and the group it leads, are still ours. A handle
    # that was handed back keeps it that way: the number the group is
    # identified by is not released while the caller may have to stop it.
    code = lifecycle.exit_status(proc, finished, left)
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


def _finalize_on_error(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    selector: selectors.BaseSelector | None,
    out: Pipe | None,
    err: Pipe | None,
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
    pipes = [pipe for pipe in (out, err) if pipe is not None]
    try:
        left, _complete, _failed = lifecycle.settle(
            proc, policy, finished=False, selector=selector, pipes=pipes
        )
        if left is None:
            # The leader is reaped here too, so it does not stay behind as a
            # zombie: a run we stopped carries no exit status, and the leader
            # is still ours until it is reaped. A leader that was handed
            # back is NOT reaped: its number keeps the group it led
            # reserved, and the group is what the caller still has to stop.
            lifecycle.reap_leader(proc)
    except BaseException as failure:
        # The cleanup failed, so the child may still be running - and a live
        # child nobody holds is a process nobody can stop. It is handed back
        # with the error, and the failure of the cleanup is beside it.
        left = lifecycle.recover(proc, policy.strategy)
        if left is None:
            # Nothing of this run is left running, so the leader is reaped:
            # a child that is GONE and not reaped stays behind as a zombie,
            # and a cleanup that failed is not a reason to leave one behind.
            with contextlib.suppress(OSError):
                lifecycle.reap_leader(proc)
        return left, failure
    return left, None


def _wait(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    selector: selectors.BaseSelector,
    pipes: list[Pipe],
    feeder: Feeder | None,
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
    deadline = None if policy.timeout is None else lifecycle.now() + policy.timeout
    while True:
        for key, _mask in selector.select(_timeout(deadline)):
            if feeder is not None and key.data is feeder:
                feeder.write()
                if feeder.done:
                    capture.unregister(selector, feeder.fd)
                    feeder.close()
            else:
                capture.serve(selector, key)
        # The cancel flag and the deadline are asked BEFORE the child is
        # looked at. The child is not reaped when the exit is noticed,
        # and a reaped child's pid may be handed to another process - so
        # a signal sent after a reap can land on somebody else's work,
        # and a group kill can land on somebody else's group. While the
        # child is ours, its pid is ours too, and the signal goes out
        # while that is still true.
        if cancelled is not None and cancelled.is_set():
            return _Reason.CANCELLED
        if deadline is not None and lifecycle.now() >= deadline:
            return _Reason.TIMED_OUT
        try:
            ended = backend.exited(proc)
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


def _drop_feeder(selector: selectors.BaseSelector, feeder: Feeder | None) -> None:
    """Take the writer out of the loop and close it.

    The payload is written by the loop and not by a thread, so the writer
    has to be closed on every way out of the loop - a run that was stopped
    owns the write end too, and a descriptor left open is a descriptor the
    next run may inherit.
    """
    if feeder is None:
        return
    capture.unregister(selector, feeder.fd)
    feeder.close()


def _timeout(deadline: float | None) -> float:
    """How long the loop may wait for a pipe event.

    Never longer than one poll interval, so the deadline and the cancel flag
    are looked at often, and never past the deadline itself.
    """
    if deadline is None:
        return BUDGETS.poll
    return max(0.0, min(BUDGETS.poll, deadline - lifecycle.now()))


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
