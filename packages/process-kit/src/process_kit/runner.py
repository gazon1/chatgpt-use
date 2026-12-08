"""The one way to start and supervise a child process.

TRIO OWNS THE ORCHESTRATION. The readers of the pipes, the writer of the
payload, the deadline, the cancellation and the tasks that wait for the
child are all Trio's: a nursery, a cancel scope, a deadline and two stream
readers. There is no selector loop here, no polling loop and no hand-made
timer - the things this package used to implement by hand are what Trio is
for, and a second implementation of them would be a second event loop.

THE CALLER OWNS THE RUNTIME. `run` is a coroutine: the caller awaits it
inside its own Trio run, and the package never calls `trio.run()` itself.
One runtime per process, one owner of it, and no nested run.

THE CHILD IS OWNED FROM THE MOMENT IT IS STARTED. Every way out of the
supervisor - the deadline, the cancel flag, the byte cap, a pipe that failed
under the reader, a cancellation from the outside, an exception - ends with
the child stopped the way the strategy promised and the descriptors closed.
An exception is PASSED ON to the caller, never swallowed into a result: a
child left running behind an exception is a process nobody owns any more.

THE DEADLINE IS THE BUDGET, AND IT IS CHECKED FIRST. The cancel flag wins
over the deadline, because it names THIS run; the deadline wins over an
exit, because a run that used up its budget is not a run that finished
inside it - and the runner cannot know when the child actually finished,
only that it had finished by the time the runner looked. A run we stopped
carries no exit status, so a timeout is a timeout and not an exit.

THE CLEANUP HAS ITS OWN BUDGETS. The deadline bounds the child's own
execution and nothing else: the graceful termination of the tree, the wait
for the survivors of the force kill, the reaping of the parent, the drain of
the pipes and the removal of the boundary are five budgets of their own, so
one timeout cannot be stretched by another stage. The cleanup survives an
outside cancellation for as long as those budgets last, and not for a
moment longer: a shield that could hang for ever would be a worse hang.

A CHILD THAT REFUSED THE SIGNAL IS HANDED BACK. The runner stopped it the
way the strategy promised and the signal did not take - a child that
changed its uid refuses the signal of the user that started it - and the
deadline ended the waiting, so the runner may not wait for it either. A live
child nobody holds is a process nobody can stop, so the result carries it:
`left_running` is the CHILD ITSELF and the boundary it belongs to, and the
caller owns both until `stop_left_running` ends them.
"""

from __future__ import annotations

import contextlib
import enum
import errno
import os
from typing import cast

import trio

from . import backend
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
from .supervision import Cancellation, OwnedProcessTree, ProcessPolicy, StreamMode

__all__ = ["left_running_of", "run", "stop_left_running"]

#: How many bytes one read asks for.
_CHUNK = 65536

#: How often a cancel flag of another kind is asked. A flag in another
#: thread cannot be waited on from here, so it is polled - but the flag that
#: IS a Trio event is waited on natively, and arrives the moment it is set.
_TICK = 0.05

#: How long the pipes are read after WE stopped the child.
#:
#: Bounded on purpose: the tree is gone, so the ends of the pipes are closed
#: and the remaining bytes arrive at once. The window is a bound, not a wait.
_TAIL = 0.2

#: How long the readers of a direct child that ended on its own are given to
#: reach EOF.
#:
#: The direct-child strategy has no drain grace of its own - it owns no tree
#: and promises nothing about a descendant - so the settle window is what
#: bounds the wait for an EOF a descendant may hold open.
_SETTLE = 2.0

#: How long the direct child is given to be reaped after it was stopped.
#:
#: The direct-child strategy may NOT wait: its promise is that the deadline
#: ends the WAITING and that nothing after it pushes the answer past that
#: moment. A child that did not take the signal is handed back instead.
_REAP_SLACK = 0.2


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


class _Capture:
    """One captured stream: the bytes that were kept, and how it ended."""

    def __init__(self, cap: int | None, *, active: bool = True) -> None:
        self.cap = cap
        self.active = active
        self.data = bytearray()
        self.capped = False
        self.failed = False
        self.eof = False
        self.done = trio.Event()


class _State:
    """What the run knows so far: the child, the streams, and the reason."""

    def __init__(self) -> None:
        self.reason: _Reason | None = None
        self.exited = False
        self.returncode: int | None = None
        self.status_error: BaseException | None = None
        self.stdout = _Capture(None, active=False)
        self.stderr = _Capture(None, active=False)
        self.done = trio.Event()
        self.exited_event = trio.Event()
        self.cleanup_error: BaseException | None = None
        self.spawn_error: int | None = None
        self.command: CommandSpec | None = None
        self.capture_complete: bool | None = None
        self.settled = False
        self.scopes: list[trio.CancelScope] = []

    def scope(self) -> trio.CancelScope:
        """A cancel scope of this run's own, so a task can be ended alone."""
        new = trio.CancelScope()
        self.scopes.append(new)
        return new

    @property
    def captures(self) -> tuple[_Capture, ...]:
        """The streams that were captured."""
        return tuple(capture for capture in (self.stdout, self.stderr) if capture.active)

    @property
    def complete(self) -> bool:
        """Did every captured stream reach EOF?

        A stream that was capped did not: the output was cut short, and that
        is a different fact from a stream that was read to its end.
        """
        return all(capture.eof for capture in self.captures)

    @property
    def settled_complete(self) -> bool:
        """Was the capture whole when the run settled?

        The answer is taken ONCE, before the tree that outlived the child is
        stopped: a descendant that held the pipe open made the capture
        incomplete, and the fact does not become false because the
        descendant was killed afterwards.
        """
        return self.complete if self.capture_complete is None else self.capture_complete

    @property
    def capped(self) -> bool:
        """Did a cap cut the output short?"""
        return any(capture.capped for capture in self.captures)

    @property
    def failed(self) -> bool:
        """Did a pipe fail under the reader?"""
        return any(capture.failed for capture in self.captures)


async def run(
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

    The caller owns the Trio runtime: `run` is a coroutine and it is awaited
    inside the caller's own `trio.run`. It never starts a runtime of its
    own.

    A child that never started is not an exception: it is a `SpawnFailed`
    outcome, so a caller can tell a missing command from a child that chose
    a non-zero exit without catching anything. A tree strategy whose
    ownership boundary cannot be created is refused the same way: the
    command does not run at all, because it cannot run with the promise the
    caller asked for.

    An exception is passed on unchanged - its type, its message and its
    traceback are the caller's own - and the child that could not be
    stopped rides along on it: `left_running_of` is how a caller gets it.
    """
    try:
        spawned = await backend.spawn(command, policy, want_stdin=stdin is not None)
    except backend.OwnershipUnavailable as error:
        # The boundary is the promise: without it the tree strategy cannot
        # keep what it says, and the command does not run.
        return RawResult(outcome=SpawnFailed(kind=SpawnFailureKind.OTHER, message=str(error)))
    except OSError as error:
        return RawResult(outcome=_spawn_failure(error, command))
    return await _supervise(spawned, policy, command, cancelled=cancelled, stdin=stdin)


async def _supervise(
    spawned: backend.Spawned,
    policy: ProcessPolicy,
    command: CommandSpec,
    *,
    cancelled: Cancellation | None,
    stdin: bytes | None,
) -> RawResult:
    """Own the child from its start to the end of the answer."""
    process = spawned.process
    state = _State()
    state.command = command
    if policy.streams is not StreamMode.INHERITED:
        state.stdout = _Capture(policy.stdout_cap)
        state.stderr = _Capture(policy.stderr_cap)
        if policy.streams is StreamMode.MERGED:
            # The two streams are ONE pipe, so there is one reader and one
            # capture: the stderr cap has nowhere to go, and the policy
            # refuses that combination.
            state.stderr = _Capture(None, active=False)
    try:
        async with trio.open_nursery() as nursery:
            nursery.start_soon(_watch_exit, process, state, spawned.error_fd)
            nursery.start_soon(_watch_cancel, cancelled, state)
            if stdin is not None and process.stdin is not None:
                nursery.start_soon(
                    _write_stdin, cast(trio.lowlevel.FdStream, process.stdin), stdin, state
                )
            if state.stdout.active and process.stdout is not None:
                nursery.start_soon(
                    _read,
                    cast(trio.lowlevel.FdStream, process.stdout),
                    state.stdout,
                    state,
                )
            if state.stderr.active and process.stderr is not None:
                nursery.start_soon(
                    _read,
                    cast(trio.lowlevel.FdStream, process.stderr),
                    state.stderr,
                    state,
                )
            if policy.timeout is None:
                await state.done.wait()
                timed_out = False
            else:
                with trio.move_on_after(policy.timeout) as deadline:
                    await state.done.wait()
                timed_out = deadline.cancelled_caught
            _decide(state, cancelled, timed_out)
            await _settle(state, spawned, policy)
        return _result(state, spawned)
    except BaseException as error:
        # An outside cancellation, or a failure of the supervisor itself:
        # the run still owns the child, so the ONE finalization happens
        # before the error travels on.
        await _settle(state, spawned, policy)
        failure = _unwrapped(error)
        left = _left_running(state, spawned)
        if left is not None:
            _attach(failure, "left_running", left)
        if state.cleanup_error is not None:
            _attach(failure, "cleanup_error", state.cleanup_error)
        if failure is error:
            raise
        raise failure from None


def _unwrapped(error: BaseException) -> BaseException:
    """The one exception a nursery failure really carries.

    A Trio nursery reports a failure as an exception GROUP, even when
    only one task failed. The caller asked for the error that broke the
    run, not a wrapper around it, so a group of one is unwrapped - and a
    group of several is passed on as it is: several tasks failed, and the
    caller has to see all of them.
    """
    if isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        only = error.exceptions[0]
        if not isinstance(only, BaseExceptionGroup):
            return only
    return error


def _decide(state: _State, cancelled: Cancellation | None, timed_out: bool) -> None:
    """Say why the run ended, in the order the answers are ranked.

    THE CANCEL FLAG WINS OVER THE DEADLINE, because it names THIS run, and
    the deadline wins over an exit the runner noticed too late: the runner
    cannot know when the child actually finished, only that it had finished
    by the time the runner looked. A cap and a failed pipe are the reasons
    the readers gave, and they are used when nothing above them applies.
    """
    if cancelled is not None and cancelled.is_set():
        state.reason = _Reason.CANCELLED
    elif timed_out:
        state.reason = _Reason.TIMED_OUT


async def _watch_exit(process: trio.Process, state: _State, error_fd: int | None = None) -> None:
    """Wait for the child to end, and take its status.

    The wait is Trio's, and the reaping is its side effect: the parent is
    reaped HERE, by the one task that waits for it. Nobody else waits for
    the same child, so there is no race over its status.

    The LAUNCHER reports a command it could not execute through a pipe,
    and the pipe is read HERE - after the child ended, so the read is at
    its end and never waits. A command that could not be executed is the
    spawn failure it has always been, and not an exit status of 126.
    """
    with state.scope():
        try:
            code = await process.wait()
        except ChildProcessError as error:
            # Somebody else reaped the child: it is gone, and how it ended
            # is not ours to know. The run says so rather than making up a
            # status.
            state.status_error = error
            code = None
        if error_fd is not None:
            state.spawn_error = backend.read_spawn_error(error_fd)
        state.exited = True
        state.returncode = code
        state.exited_event.set()
        state.done.set()


async def _watch_cancel(cancelled: Cancellation | None, state: _State) -> None:
    """Wait for the caller's cancel flag, and end the run when it is set."""
    with state.scope():
        if cancelled is None:
            return
        if isinstance(cancelled, trio.Event):
            # The native case: the flag is waited on, so the cancellation
            # arrives the moment it is set.
            await cancelled.wait()
        else:
            # A flag of another kind cannot be waited on from here, so it
            # is asked at a bounded interval.
            while not cancelled.is_set():
                await trio.sleep(_TICK)
        state.reason = _Reason.CANCELLED
        state.done.set()


async def _write_stdin(stream: trio.lowlevel.FdStream, payload: bytes, state: _State) -> None:
    """Write the payload and close the write end of the pipe.

    A child that closed its stdin before the payload was written is the
    child's own choice, and it does not break the run: the write ends and
    the run carries on.
    """
    with state.scope():
        try:
            await stream.send_all(payload)
        except (trio.BrokenResourceError, trio.ClosedResourceError, OSError):
            pass
        finally:
            with contextlib.suppress(OSError, trio.ClosedResourceError):
                stream.close()


async def _read(stream: trio.lowlevel.FdStream, capture: _Capture, state: _State) -> None:
    """Read one stream to its end, and keep what the cap allows.

    THE CAP IS APPLIED WHILE THE PIPE IS READ: the reader stops at the cap
    instead of draining the rest, because the rest is output nobody will
    read, and the run's memory stays bounded by the cap.

    A pipe that FAILED under the reader is its own fact: the capture is a
    prefix and no more is coming, and the child is stopped - a pipe nobody
    reads blocks the child that writes to it.
    """
    with state.scope():
        try:
            while True:
                chunk = await stream.receive_some(_CHUNK)
                if not chunk:
                    capture.eof = True
                    return
                room = None if capture.cap is None else capture.cap - len(capture.data)
                if room is None:
                    capture.data += chunk
                    continue
                if room <= 0 or len(chunk) > room:
                    capture.data += chunk[: max(room, 0)]
                    capture.capped = True
                    state.reason = _Reason.CAPPED
                    state.done.set()
                    return
                capture.data += chunk
        except (trio.ClosedResourceError, trio.BrokenResourceError):
            # The run closed the pipe under the reader: the capture is over
            # because the run said so, and not because the pipe failed.
            capture.eof = True
        except OSError:
            capture.failed = True
            state.reason = _Reason.CAPTURE_FAILED
            state.done.set()
        finally:
            capture.done.set()


async def _settle(state: _State, spawned: backend.Spawned, policy: ProcessPolicy) -> None:
    """The ONE finalization: stop, drain, settle the tree, reap.

    THE ORDER IS THE CONTRACT, and it is five steps: the tree is asked to
    END, the captured output is DRAINED, the descendants that outlived the
    child are SETTLED, the parent is REAPED, and the boundary is REMOVED.

    A run that ended on its own gives its readers the strategy's drain
    grace FIRST: a descendant may still hold the pipe, and the bytes it
    wrote are still ours to read. A run that was stopped gives its readers
    the short tail window instead: it spent its budget.

    The cleanup is SHIELDED, so an outside cancellation cannot cut it in
    half - and every stage of it has a budget of its own, so the shield
    cannot hang for ever.
    """
    if state.settled:
        # The ONE finalization happens once: a run that ends in an
        # exception settles the tree on the way out, and the exception is
        # then reported. Settling twice is not a race, but it is twice the
        # work for one run.
        return
    state.settled = True
    with trio.CancelScope(shield=True):
        if state.reason is None:
            await _drain(state, _drain_budget(policy))
            state.capture_complete = state.complete
        await _stop(state, spawned, policy)
        await _reap(state, spawned.process, policy)
        await _drain(state, _TAIL)
        await _close_boundary(state, spawned)
        for scope in state.scopes:
            scope.cancel()
        _close_streams(spawned)
        if state.exited:
            # THE CHILD IS GONE, so the descriptor that referred to it is
            # of no use to anybody: it is closed here. A child that is
            # STILL RUNNING keeps its descriptor, because the handle the
            # caller gets is what stops it.
            backend.close_pidfd(spawned.pidfd)


async def _stop(state: _State, spawned: backend.Spawned, policy: ProcessPolicy) -> None:
    """Stop what this run owns, the way the strategy promised.

    THE TREE gets the strategy's terminate grace, and the grace is the
    TREE's: the whole window passes, whatever the parent does, because the
    descendant that is shutting itself down cleanly is what the grace is
    for. The direct child gets no grace at all: it is signalled, and it is
    not waited for.
    """
    boundary = spawned.boundary
    if boundary is None:
        if not state.exited:
            backend.stop_direct_child(spawned.pidfd)
        return
    grace = (
        policy.strategy.terminate_grace if isinstance(policy.strategy, OwnedProcessTree) else 0.0
    )
    try:
        await backend.stop_tree(boundary, grace)
    except backend.KillFailed as error:
        # THE KERNEL REFUSED TO KILL THE WHOLE TREE, and nothing weaker is
        # done instead: the cleanup failed, and the failure is reported
        # beside the outcome and never over it.
        if state.cleanup_error is None:
            state.cleanup_error = error


async def _reap(state: _State, process: trio.Process, policy: ProcessPolicy) -> None:
    """Wait for the parent to be reaped, with a bounded window.

    The wait is the runner's own task, so the reaping happens in one place
    and the status is the child's own. A child that is still running when
    the window is over is the CALLER's: it is handed back, and it is not
    lost.
    """
    budget = backend.REAP_WAIT if isinstance(policy.strategy, OwnedProcessTree) else _REAP_SLACK
    with trio.move_on_after(budget):
        await state.exited_event.wait()
    if not state.exited:
        # THE TASK THAT REAPS THE PARENT DID NOT SURVIVE - it was the one
        # that failed. The parent is dead and unreaped, and an unreaped
        # parent is still inside the boundary: the kernel refuses to take a
        # cgroup away from the processes in it. So the parent is reaped
        # HERE, and the boundary can be removed.
        with trio.move_on_after(_REAP_SLACK):
            with contextlib.suppress(ChildProcessError):
                code = await process.wait()
                state.exited = True
                state.returncode = code


async def _drain(state: _State, budget: float) -> None:
    """Give the readers a bounded window to reach EOF."""
    captures = state.captures
    if not captures or budget <= 0:
        return
    with trio.move_on_after(budget):
        for capture in captures:
            await capture.done.wait()


async def _close_boundary(state: _State, spawned: backend.Spawned) -> None:
    """Remove the ownership boundary, and only an empty one.

    A boundary that still holds the child is the CALLER's now: the child
    refused the signal, so the caller owns it and the boundary with it. A
    boundary that holds something else after the tree was stopped is a
    CLEANUP ERROR, and the error carries the boundary so the caller can see
    what survived.
    """
    boundary = spawned.boundary
    if boundary is None or not state.exited:
        return
    try:
        await backend.close_boundary(boundary)
    except (
        backend.BoundaryNotEmpty,
        backend.BoundaryUnreadable,
        backend.KillFailed,
        OSError,
    ) as error:
        state.cleanup_error = error


def _close_streams(spawned: backend.Spawned) -> None:
    """Close the pipes of the child, whatever the run ended with."""
    if spawned.error_fd is not None:
        with contextlib.suppress(OSError):
            os.close(spawned.error_fd)
        spawned.error_fd = None
    process = spawned.process
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is None:
            continue
        with contextlib.suppress(OSError, trio.ClosedResourceError):
            cast(trio.lowlevel.FdStream, stream).close()


def _drain_budget(policy: ProcessPolicy) -> float:
    """How long the readers may take to reach EOF once the child is gone.

    The tree strategy owns its drain grace; the direct child has none of
    its own, so the settle window is what bounds the wait.
    """
    if isinstance(policy.strategy, OwnedProcessTree):
        return policy.strategy.drain_grace or 0.0
    return _SETTLE


def _outcome(state: _State) -> Outcome:
    """The one closed vocabulary, decided by what actually happened.

    A run we stopped says WHICH of the two stopped it. A child that
    finished on its own is `Exited` - unless its output hit the cap, which
    is `Capped` whatever the child did afterwards, or the capture did not
    finish, which is `IncompleteCapture`, or the pipe failed under the
    reader, which is `CaptureFailed`.

    A failed pipe outranks a cap: once the pipe cannot be read there is no
    knowing how much of the output there was, so calling it a cap would be
    a guess about a limit that may never have been reached.
    """
    if state.reason is _Reason.CANCELLED:
        return Cancelled()
    if state.reason is _Reason.TIMED_OUT:
        return TimedOut()
    if state.failed:
        return CaptureFailed()
    if state.spawn_error is not None:
        return _spawn_failure_of(state.spawn_error, state.command)
    if state.capped:
        return Capped()
    if not state.settled_complete:
        return IncompleteCapture()
    return Exited()


def _status(state: _State, outcome: Outcome) -> int | None:
    """The exit status the result carries, if any.

    A run we stopped carries no exit status: the child did not choose one.
    A run that ended with the child carries its own status, and a capped or
    a failed capture carries it only when the child had already finished.
    """
    if isinstance(outcome, TimedOut | Cancelled | SpawnFailed):
        return None
    if state.exited and state.returncode is not None:
        return state.returncode
    return None


def _left_running(state: _State, spawned: backend.Spawned) -> LeftRunning | None:
    """The child that is still running, and the caller's now."""
    if state.exited:
        return None
    return LeftRunning(process=spawned.process, boundary=spawned.boundary, pidfd=spawned.pidfd)


def _result(state: _State, spawned: backend.Spawned) -> RawResult:
    """The answer, from what the run knows."""
    if state.status_error is not None:
        raise state.status_error
    outcome = _outcome(state)
    return RawResult(
        outcome=outcome,
        stdout=bytes(state.stdout.data),
        stderr=bytes(state.stderr.data),
        returncode=_status(state, outcome),
        left_running=_left_running(state, spawned),
        cleanup_error=state.cleanup_error,
    )


async def stop_left_running(child: LeftRunning) -> bool:
    """Stop a child the run handed back, and reap it.

    The child refused the signal the runner sent, so it was STILL RUNNING
    when the run ended, and the caller owns it from that moment. This is
    the other end of that promise: the child is stopped here, and it is
    reaped, so it does not stay behind as a zombie.

    The tree is stopped only when this invocation created the boundary: a
    boundary that belongs to somebody else is not ours to kill, and the
    handle says which boundary this is. The stop is the hard one - no
    grace, no asking - because the caller asked for the child to be gone
    NOW.

    True when the child is GONE, False when it is still running: a signal
    the operating system refused is not a stopped child, and it must not
    be dressed up as one.
    """
    process = child.process
    if backend.is_running(process):
        if child.boundary is not None:
            await backend.stop_tree(child.boundary, 0.0)
        elif child.pidfd is not None:
            backend.stop_direct_child(child.pidfd)
        else:
            # A handle the library did not build carries no descriptor, and
            # a signal by number is the only thing left to try.
            with contextlib.suppress(OSError):
                process.kill()
    gone = False
    with trio.move_on_after(backend.REAP_WAIT):
        await process.wait()
        gone = True
    if not gone:
        gone = not backend.is_running(process)
    if gone and child.pidfd is not None:
        # The child is gone, so the descriptor that referred to it is of no
        # use to anybody any more.
        backend.close_pidfd(child.pidfd)
    if gone and child.boundary is not None:
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(child.boundary)
    return gone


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


def _spawn_failure_of(number: int, command: CommandSpec | None) -> SpawnFailed:
    """Classify a command the launcher could not execute.

    The launcher reports the errno of the failed execution, and the errno is
    what tells the three facts apart: a command that is not there, a command
    that may not be run, and any other refusal of the operating system.
    """
    if number == errno.ENOENT:
        kind = SpawnFailureKind.MISSING_EXECUTABLE
    elif number in (errno.EACCES, errno.EPERM):
        kind = SpawnFailureKind.PERMISSION_DENIED
    else:
        kind = SpawnFailureKind.OTHER
    name = command.executable if command is not None else "the command"
    message = f"[Errno {number}] {os.strerror(number)}: '{name}'"
    return SpawnFailed(kind=kind, errno=number, message=message)


def _spawn_failure(error: OSError, command: CommandSpec) -> SpawnFailed:
    """Classify a child that could not be started.

    A missing executable and a permission failure are DIFFERENT facts, and
    a caller that has to report one of them to a human needs to tell them
    apart: the first is a typo, the second is a policy. A missing WORKING
    DIRECTORY is a third fact, and the operating system names the path it
    could not open - so the name is what tells the three apart.
    """
    filename = error.filename
    if isinstance(error, FileNotFoundError):
        kind = (
            SpawnFailureKind.MISSING_EXECUTABLE
            if filename == command.executable
            else SpawnFailureKind.OTHER
        )
    elif isinstance(error, PermissionError):
        kind = (
            SpawnFailureKind.PERMISSION_DENIED
            if filename in (None, command.executable)
            else SpawnFailureKind.OTHER
        )
    else:
        kind = SpawnFailureKind.OTHER
    return SpawnFailed(kind=kind, errno=error.errno, message=str(error))
