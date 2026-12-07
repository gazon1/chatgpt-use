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

THE DEADLINE BOUNDS THE CHILD, AND THE CAPTURE HAS A WINDOW OF ITS OWN. The
deadline is the budget for the child's own execution, and nothing the
runner does to the child may push the answer past it. The CAPTURE is the
one thing that may answer later: a child that ends on its own may leave a
descendant holding the pipe, and the readers are given the strategy's drain
grace to reach EOF. That window is a separate, bounded budget - the drain
grace, or the settle window where the strategy has none - and it is not
taken away from a run that was STOPPED: a run that spent its budget has
its readers closed at once.

AN EXCEPTION DOES NOT LOSE THE CHILD. A run that ends in an exception still
owns the child it started, and the cleanup stops it the way the strategy
promised. A child that REFUSED the signal is not lost with the error: the
handle travels with the error, and the caller owns the child from then on.
The error that propagates is the one that broke the run - a
`KeyboardInterrupt` stays a `KeyboardInterrupt` - and a failure of the
cleanup is reported beside it, never over it.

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
import signal
import subprocess
import sys
import time
from typing import Any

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

#: How long the loop waits for a pipe event before it looks at the deadline,
#: the cancel flag and the exit status again.
_POLL = 0.05

#: How long the readers of a finished child are given to reach EOF when the
#: strategy has no drain grace of its own.
#:
#: The direct-child strategy closes the pipes rather than reading them to the
#: end, but the bytes the child already wrote are still in the pipe: a reader
#: that is closed at once loses them. So the readers get this bounded settle,
#: and a descendant that holds the pipe open past it ends the capture as
#: incomplete rather than as a hang.
_SETTLE = 2.0

#: How long a stopped child is given to be reaped before it is left alone.
#:
#: A child this user may not be able to signal - a `sudo` that changed the
#: uid - refuses the signal, and asking twice does not help. The answer is
#: still the answer, and the reaping is best effort. Only the OWNED group is
#: waited for this long: the direct-child strategy may not add a second to
#: the deadline, so it gets the slack below instead.
_REAP = 1.0

#: How long the direct-child strategy polls a stopped child for, without
#: ever blocking on it.
#:
#: The deadline ends the WAITING, so the answer cannot wait for a child that
#: may be unkillable. A child that died anyway is still reaped - a poll is
#: not a wait - and one that did not is left to the caller.
_REAP_SLACK = 0.05

#: How long the pipes are drained after the group that held them was stopped.
#:
#: Bounded on purpose: the descendant is gone, so its end of the pipe closes
#: and the remaining bytes arrive at once. The window is a bound, not a wait.
_TAIL = 0.2

#: How many bytes one read asks for.
_CHUNK = 65536

#: The flags that ask the operating system about the leader WITHOUT reaping
#: it.
#:
#: `WNOWAIT` says the child is done and leaves it waitable: it is a zombie
#: that keeps its pid - and the group it leads - reserved. That is what the
#: cleanup needs: the group is signalled while the leader is still ours, so
#: a kill cannot land on a group the operating system handed to somebody else
#: in the meantime.
#:
#: There is no fallback to `Popen.poll()`, which reaps: the package supports
#: Linux only, and a fallback that quietly gave the ownership up would put
#: the group back in the hands of a number that may belong to somebody else.
_WAIT = os.WEXITED | os.WNOWAIT | os.WNOHANG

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


def _now() -> float:
    """The clock the DEADLINE is measured against.

    One function, so a test can put the deadline and the child's exit in a
    known order instead of hoping the scheduler does it for them.
    """
    return time.monotonic()


def run(
    command: CommandSpec,
    policy: ProcessPolicy,
    *,
    cancelled: Cancellation | None = None,
    stdin: bytes | None = None,
) -> RawResult:
    """Run `command` under `policy`, and say how it ended.

    `cancelled` is the per-invocation cancel flag and `stdin` is the
    per-invocation payload: neither belongs to the command or the policy,
    because both belong to ONE call.

    A child that never started is not an exception: it is a `SpawnFailed`
    outcome, so a caller can tell a missing command from a child that chose
    a non-zero exit without catching anything.

    An exception is passed on unchanged - its type, its message and its
    traceback are the caller's own - and the child that could not be
    stopped rides along on it: `left_running_of` is how a caller gets it.
    """
    kwargs: dict[str, Any] = _streams(policy.streams)
    kwargs["stdin"] = subprocess.PIPE if stdin is not None else subprocess.DEVNULL
    # The group strategy owns a fresh session, so the group is the child's own
    # and this invocation owns it. The direct-child strategy inherits the
    # caller's session and group, exactly as a plain child does.
    kwargs["start_new_session"] = isinstance(policy.strategy, OwnedProcessGroup)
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
    # leave it running behind our back, so it is stopped the way the
    # strategy promised and the exception is passed on to the caller.
    try:
        return _supervise(proc, policy, cancelled=cancelled, stdin=stdin)
    except BaseException as error:
        # The child was started and the run cannot answer for it. The
        # cleanup stops it the way the strategy promised, and a child that
        # REFUSED the signal is not lost: the handle travels with the
        # error, and the caller owns the child from then on. The error
        # that propagates is the one that broke the run - a
        # `KeyboardInterrupt` stays a `KeyboardInterrupt` - and a failure
        # of the cleanup is reported BESIDE it instead of over it.
        left, cleanup_error = _abandon(proc, policy.strategy)
        if left is not None:
            _attach(error, "left_running", left)
        if cleanup_error is not None:
            _attach(error, "cleanup_error", cleanup_error)
        raise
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
    """Stop a child the run handed back, and reap it.

    The child refused the signal the runner sent, so it was STILL RUNNING
    when the run ended, and the caller owns it from that moment. This is
    the other end of that promise: the child is stopped here, and it is
    reaped, so it does not stay behind as a zombie.

    The group is signalled only when this invocation created it. A group
    that belongs to somebody else is not ours to kill, and the handle says
    which group this is.

    The signal goes through the PROCESS the handle holds, never through a
    bare number: the handle keeps the child unreaped, so its pid is still
    reserved and cannot be handed to somebody else, and the process knows
    whether it is still alive. A child that died on its own is not
    signalled at all - there is nothing to stop, and its number may already
    belong to somebody else.

    True when the child is GONE, False when it is still running: a signal
    the operating system refused is not a stopped child, and it must not
    be dressed up as one.
    """
    process = child.process
    if process.returncode is None:
        if child.owns_group:
            _kill_group(process)
        else:
            # `Popen.kill()` asks the process first: a child that died on
            # its own is not signalled again, and its number - which the
            # operating system may have handed to somebody else already -
            # is not touched.
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                process.kill()
    # The child may be one this user cannot signal at all, and a wait for it
    # would block for ever. So it is waited for a bounded moment, and one
    # that is still alive is left to the caller.
    return _wait_gone(process, _REAP)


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
    """
    selector = selectors.DefaultSelector()
    try:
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
        reason, left = _wait(proc, policy, selector, pipes, feeder, cancelled)
        # The child is gone. A DESCENDANT may still hold the pipe, so the
        # readers are given a bounded chance to reach EOF.
        complete = _drain(selector, pipes, _grace(policy, reason))
        failed = any(pipe.failed for pipe in pipes)
        if not complete:
            _stop_the_rest(proc, policy, selector, pipes)
        # The child's own exit status - and the reaping of the leader. The
        # reaping happens HERE, after the cleanup: while the leader is
        # unreaped its pid, and the group it leads, are still ours.
        code = _exit_status(proc, reason)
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
    finally:
        selector.close()


def _wait(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    selector: selectors.BaseSelector,
    pipes: list[_Pipe],
    feeder: _Feeder | None,
    cancelled: Cancellation | None,
) -> tuple[_Reason, LeftRunning | None]:
    """Wait for the child to end, and stop it when the policy says so.

    Returns why the run ended (the runner's own reason) and the child that
    refused the signal and is still running: it is handed back instead of
    being lost. The child's own exit status is NOT returned: a run we
    stopped carries no exit status, and a run that ended with the child has
    its status taken after the cleanup, when the leader is reaped.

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
                return _Reason.CANCELLED, _stop_and_reap(proc, policy.strategy)
            if deadline is not None and _now() >= deadline:
                return _Reason.TIMED_OUT, _stop_and_reap(proc, policy.strategy)
            if _exited(proc):
                # The child is done, and it is NOT reaped: the leader keeps
                # its pid - and the group it leads - until the cleanup is
                # over, so the group kill cannot land on a stranger's group.
                return _Reason.EXITED, None
            if any(pipe.failed for pipe in pipes):
                # The pipe FAILED under the reader, so it cannot be read again.
                # The child may be writing to it right now, and a pipe nobody
                # reads blocks the writer for ever - so the capture failure
                # stops the child instead of waiting for a child that may never
                # finish. It is not a cap and not a timeout: it is its own fact.
                return _Reason.CAPTURE_FAILED, _stop_and_reap(proc, policy.strategy)
            if any(pipe.capped for pipe in pipes):
                # The cap is the point of this call: stop the child rather than
                # keep draining output nobody will read.
                return _Reason.CAPPED, _stop_and_reap(proc, policy.strategy)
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
        return _POLL
    return max(0.0, min(_POLL, deadline - _now()))


def _exited(proc: subprocess.Popen[Any]) -> bool:
    """Has the child ended? WITHOUT reaping it.

    `Popen.poll()` reaps, and a reaped child's pid may be handed to another
    process - and the group it led may be handed to another group. The
    cleanup still has to settle that group, so the leader stays ours:
    `waitid(WNOWAIT)` says the child is done and leaves it waitable, and a
    zombie keeps its pid reserved.

    A signal that interrupted the question is not an answer: the question
    is asked again. Any other failure is a failure to ANSWER, and it is
    passed on to the caller: the run cannot promise an ownership it cannot
    prove, and the caller has to hear about that rather than get a result
    that says everything was tidy.
    """
    while True:
        try:
            return os.waitid(os.P_PID, proc.pid, _WAIT) is not None
        except InterruptedError:
            continue


def _gone(proc: subprocess.Popen[Any]) -> bool:
    """Is the child gone? WITHOUT reaping it.

    The leader is reaped at the END of the run, after the group is settled:
    a reaped leader's number may be handed to somebody else, and the group
    it leads may be handed to another group. So the question is asked without
    reaping, and the leader keeps its number until the cleanup is done.

    A leader that is not waitable any more is gone - somebody reaped it -
    and a question that failed is not an answer: a child that may be gone
    is not one that may be stopped, so it is left to the caller.
    """
    while True:
        try:
            return os.waitid(os.P_PID, proc.pid, _WAIT) is not None
        except InterruptedError:
            # The question was interrupted, not answered: ask it again.
            # The retry is a LOOP and not a recursion - a process that keeps
            # taking signals must not turn the cleanup into a
            # `RecursionError`.
            continue
        except ChildProcessError:
            # Not our child any more: it is gone, and somebody reaped it.
            return True
        except OSError:
            return False


def _ours(proc: subprocess.Popen[Any]) -> bool:
    """Is the leader still our child, and does it still hold its number?

    `waitid(WNOWAIT)` answers without reaping: a leader that is still
    waitable is a leader whose number is still ours, and the group it leads
    is ours with it. A leader we cannot ask about - one that somebody else
    reaped, or one whose question failed - is a leader whose number may be
    somebody else's by now, and the group is left alone: reaching for it
    could stop a stranger's processes.
    """
    while True:
        try:
            os.waitid(os.P_PID, proc.pid, _WAIT)
        except InterruptedError:
            # The question was interrupted, not answered: ask it again, in
            # a loop and not in a recursion.
            continue
        except (ChildProcessError, OSError):
            return False
        return True


def _exit_status(proc: subprocess.Popen[Any], reason: _Reason) -> int | None:
    """The child's own exit status, and the reaping of the leader.

    A run we stopped carries no exit status: the child did not choose one.
    A run that ended with the child has its own status, and the leader is
    reaped HERE - after the pipes are drained and the group is settled,
    because an unreaped leader keeps its pid, and the group it leads,
    reserved.
    """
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
    """
    if not _gone(proc):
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


def _drain(selector: selectors.BaseSelector, pipes: list[_Pipe], seconds: float) -> bool:
    """Read the pipes for `seconds`. True when every one of them reached EOF.

    A pipe that a descendant holds open never reaches EOF, and the wait has
    to end at some moment: that is what turns "waits for ever" into "waits a
    moment".
    """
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
    selector: selectors.BaseSelector,
    pipes: list[_Pipe],
) -> None:
    """The capture did not finish: stop what this run still owns.

    The group strategy stops the OWNED group, so a descendant that held the
    pipe does not outlive the run that started it - the same promise the
    deadline keeps. The direct-child strategy never signals a group: the
    descendant keeps running, and only the read ends are closed here.
    """
    if isinstance(policy.strategy, OwnedProcessGroup):
        _kill_group(proc)
        _drain(selector, pipes, _TAIL)
        return
    _drain(selector, pipes, 0.0)


def _stop(proc: subprocess.Popen[Any], strategy: object) -> None:
    """Stop the child the way the strategy promised.

    The group strategy signals the OWNED group - the child leads a session it
    was given for exactly this - and falls back to the single process when
    the group is already gone. The direct-child strategy signals the direct
    child ONLY: `killpg` is never called, because a group it did not create
    belongs to somebody else.
    """
    if isinstance(strategy, OwnedProcessGroup):
        _kill_group(proc)
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        proc.kill()


def _kill_group(proc: subprocess.Popen[Any]) -> None:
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
    """
    if not _ours(proc):
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        # The group is gone and the child is not: the signal goes to the
        # child itself. It is `os.kill` and not `Popen.kill()`, because the
        # poll that `Popen.kill()` does first would REAP the leader - and
        # the exit status the run has to report would be taken away from
        # it by the very call that stops it.
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(proc.pid, signal.SIGKILL)


def _abandon(
    proc: subprocess.Popen[Any], strategy: object
) -> tuple[LeftRunning | None, BaseException | None]:
    """Stop the child the run cannot answer for, and say who owns it now.

    An exception brought us here, and it is NOT swallowed: the caller sees
    it. But the child was started, and a child left running behind an
    exception is a process nobody owns any more - so it is stopped the way
    the strategy promised and reaped the same way.

    Two things can go wrong, and neither may hide the error that brought
    us here:

    - the child may REFUSE the signal, and then it is still running: the
      handle is the caller's now, and it travels with the error;
    - the cleanup itself may fail, and then that failure is reported
      beside the original error instead of over it.
    """
    cleanup_error: BaseException | None = None
    try:
        _stop(proc, strategy)
        gone = _reap(proc, strategy)
    except BaseException as failure:
        cleanup_error = failure
        gone = not _still_running(proc)
    if gone:
        _reap_leader(proc)
        return None, cleanup_error
    return _hand_back(proc, strategy), cleanup_error


def _still_running(proc: subprocess.Popen[Any]) -> bool:
    """Is the child still alive? The question is asked without reaping it."""
    return not _gone(proc)


def _hand_back(proc: subprocess.Popen[Any], strategy: object) -> LeftRunning:
    """The child that is still running, and the caller's now."""
    return LeftRunning(process=proc, owns_group=isinstance(strategy, OwnedProcessGroup))


def _wait_gone(proc: subprocess.Popen[Any], timeout: float) -> bool:
    """Wait for the child to end, and take its status. False when it did not.

    The status is taken with `waitpid` and not with `Popen.wait()`: when the
    child has been reaped by somebody else, CPython turns the `ECHILD` into
    the status 0, and the runner hands out no status it did not get.
    """
    stop = _now() + timeout
    while True:
        try:
            pid, status = os.waitpid(proc.pid, os.WNOHANG)
        except InterruptedError:
            continue
        except ChildProcessError:
            # Somebody else reaped it: it is gone, and its status is not
            # ours to know.
            if proc.returncode is None:
                proc.returncode = _DEAD
            return True
        if pid == proc.pid:
            code = _decode(status)
            if code is not None:
                proc.returncode = code
            return True
        if _now() >= stop:
            return False
        time.sleep(0.001)


def _stop_and_reap(proc: subprocess.Popen[Any], strategy: object) -> LeftRunning | None:
    """Stop the child, and hand it back when the signal did not take.

    A child that refused the signal is still running, and a child nobody
    holds is a child nobody can stop. So it is handed back - with the process
    and the ownership of its group - instead of being lost behind a result
    that says the deadline stopped it.
    """
    _stop(proc, strategy)
    if _reap(proc, strategy):
        return None
    return _hand_back(proc, strategy)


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

    The direct-child strategy may NOT wait: its promise is that the deadline
    ends the WAITING and that nothing after it pushes the answer past that
    moment. A child this user cannot signal - a `sudo` that changed the
    uid - stays alive, and waiting for it would add a second the caller
    never asked for. The child is ASKED instead, without ever blocking: one
    that died anyway is gone, and one that did not is left to the caller,
    who still owns it.
    """
    stop = _now() + (_REAP if isinstance(strategy, OwnedProcessGroup) else _REAP_SLACK)
    while True:
        if _gone(proc):
            return True
        if _now() >= stop:
            return False
        time.sleep(0.001)


def _grace(policy: ProcessPolicy, reason: _Reason) -> float:
    """How long the readers may take to reach EOF once the child is gone.

    A run we stopped has spent its deadline, so its readers are closed at
    once: the answer comes back on time. A run that finished on its own gets
    the strategy's own drain grace, or the runner's bounded settle when the
    strategy has none.

    The window is a budget of its own, and it is the one thing that may
    answer after the deadline: the deadline bounds the CHILD, and the
    capture is what is left over.
    """
    if reason is not _Reason.EXITED:
        return 0.0
    if isinstance(policy.strategy, OwnedProcessGroup):
        return policy.strategy.drain_grace or 0.0
    return _SETTLE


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
