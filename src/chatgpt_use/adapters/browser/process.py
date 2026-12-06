"""The one way this tool runs a subprocess: a real deadline and a clean kill.

Issue #2 (parent #21). The Rust port had a timeout argument that was ignored
and a blocking wait, so a wedged `chrome-use` could hold a whole turn — and
with it the global ChatGPT lock — hostage. This module is the replacement,
and every `chrome-use` invocation goes through it.

The rules, in one place:

- **One deadline.** It covers the whole invocation — the creation of the
  process included — and the child's whole life, the output collection
  included, not just the wait for the exit status. A child that was started
  late does not get a fresh budget. A creation that stalls cannot hold the
  caller past the budget either: the run returns within the budget plus
  `SPAWN_GRACE`, and the child that appears afterwards is stopped by a
  background cleanup as soon as it exists (#38).
- **One cleanup path.** On every exit after the spawn — a timeout, a
  cancellation, or an unexpected error — the child *this call spawned* is
  terminated, given a bounded grace period, killed if it is still there, and
  reaped. Nothing else is signalled: not the shared Chrome, not the browser
  daemon, not the profile, not another session's tab.
- **The parent cannot be shut down over the child's head — and that is not
  this module's decision.** A SIGTERM to the parent becomes a cancellation of
  the run, so the child is stopped and reaped before the parent dies; the
  child sits in its own session, so a signal aimed at the parent's process
  group never reaches it. The process-wide disposition belongs to
  `chatgpt_use.infrastructure.lifecycle`, not to a subprocess adapter (#36): this module
  says which child it owns, and stops it when its run is cancelled. The
  registration goes up *before* the child is created, so a signal in that one
  moment still finds a cleanup; the creation itself is never lost to a
  cancellation, so a child that exists is a child we stop.
- **The promise has a boundary, and it is the same on every platform.** The
  child is stopped when the parent is stopped in a way the parent can
  observe: a SIGTERM on POSIX, a Ctrl-C anywhere. A stop the process cannot
  observe — a POSIX SIGKILL, a Windows `TerminateProcess` — leaves the child
  behind on every platform, and so does a parent that never runs the
  lifecycle owner (a library user, a run in a thread that is not the main
  one). Both are written down in `docs/browser-ownership.md` §1.2.
- **The cleanup is shielded.** A cancellation that arrives while the cleanup
  runs must not skip the reaping; a child that is not reaped is a child that
  keeps running behind our back.
- **Bounded memory.** At most `MAX_OUTPUT` bytes of each output stream are
  kept; the rest is drained and dropped, so a runaway child cannot fill our
  memory before the deadline stops it.
- **Four typed outcomes.** A timeout, a cancellation, a spawn failure and a
  non-zero exit are four different errors, not one "the command failed".
- **No claims about the submission.** This adapter knows that a child was
  killed; it does not know whether the prompt it carried had already reached
  ChatGPT. A cancelled child is therefore reported as `submitted: unknown`,
  and the layer above, which knows, says what it knows.

The process tree below the child is not ours: a `chrome-use` invocation
leaves a *daemon* behind that belongs to its session — every later call with
the same `--session` reuses it — and the browser it drives is the user's own
Chrome. Killing the tree would kill a session somebody else is using, so
this module stops the child it started and nothing else. The ownership
argument is in `docs/browser-ownership.md` (#3).
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from ...domain.errors import AppError, ErrorKind, Submitted
from ...infrastructure.lifecycle import coordinator
from .scripts import MIN_BUDGET

__all__ = [
    "MAX_OUTPUT",
    "MIN_TIMEOUT",
    "POLL",
    "REAP_WAIT",
    "SPAWN_GRACE",
    "TERM_GRACE",
    "ProcessCancelled",
    "ProcessError",
    "ProcessFailed",
    "ProcessResult",
    "ProcessSpawnError",
    "ProcessTimeout",
    "ProcessWaitError",
    "run_process",
]

#: How long a signalled child may take to exit before it is killed.
TERM_GRACE = 2.0

#: How long the cleanup waits for the killed child to be reaped. The kill is
#: not a promise; the bound is there for the case where it did not get
#: through.
REAP_WAIT = 1.0

#: How often the deadline and the cancel flag are looked at.
POLL = 0.02

#: How far past its budget a run may be held by the creation of its child
#: before it gives up on the creation and returns (#38). The creation cannot
#: be interrupted — that is what keeps a child from being lost — so it is
#: bounded instead, and the child it produces is stopped when it appears.
SPAWN_GRACE = 1.0

#: How much of a child's output is kept in memory, per stream. The rest is
#: drained and dropped, so a runaway child cannot eat our memory.
MAX_OUTPUT = 4 * 1024 * 1024

#: How much of a pipe is read at a time.
_CHUNK = 64 * 1024

#: The shortest deadline that is still a deadline.
#:
#: It is the floor of every budget the browser adapter is given, and the
#: flows that spend a budget know it: a change that is started below the
#: floor would be raised to it, and would run past the deadline it was
#: given.
MIN_TIMEOUT = MIN_BUDGET


class ProcessError(AppError):
    """The base of the typed process failures.

    Every one of them is an `AppError`, so the CLI renders them like any
    other contract error; the subclasses are what makes the outcomes
    distinguishable.
    """


class ProcessTimeout(ProcessError):
    """The deadline passed. The owned child was terminated and reaped.

    Unless the message says otherwise: a child that could not be confirmed
    reaped may still be running, and the message says that instead.
    """

    def __init__(
        self,
        message: str,
        *,
        pid: int | None = None,
        returncode: int | None = None,
        submitted: Submitted | None = None,
    ) -> None:
        super().__init__(ErrorKind.timeout, message, submitted=submitted)
        self.pid = pid
        self.returncode = returncode


class ProcessCancelled(ProcessError):
    """The caller cancelled. The owned child was terminated and reaped.

    Unless the message says otherwise: a child that could not be confirmed
    reaped may still be running.

    The submission state is `unknown`, not `no`: this adapter knows that the
    child was killed, not whether the prompt it carried had already reached
    ChatGPT. The layer above knows that, and it says so — a cancelled child
    must not be reported as "nothing was sent" on the adapter's word alone.
    The chrome-use adapter maps this into the channel's error and the turn's
    own flag decides the submission state from there.
    """

    def __init__(
        self,
        message: str,
        *,
        pid: int | None = None,
        returncode: int | None = None,
        submitted: Submitted = Submitted.unknown,
    ) -> None:
        super().__init__(ErrorKind.cancelled, message, submitted=submitted)
        self.pid = pid
        self.returncode = returncode


class ProcessSpawnError(ProcessError):
    """The child could not be started at all."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorKind.error, message)


class ProcessFailed(ProcessError):
    """The child ran and exited non-zero."""

    def __init__(self, message: str, *, returncode: int, stdout: str, stderr: str) -> None:
        super().__init__(ErrorKind.error, message)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class ProcessWaitError(ProcessError):
    """The child ran, but its exit status could not be collected."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorKind.error, message)


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """What a finished child produced."""

    argv: tuple[str, ...]
    exit_code: int
    stdout: str
    stderr: str


class _Deadline(Exception):
    """The deadline passed."""


class _CancelFlag(Exception):
    """The caller asked for the run to stop."""


class _Stalled(Exception):
    """The creation of the child outlasted the budget; the run gives up on it."""


async def run_process(
    argv: Sequence[str],
    *,
    timeout: float,
    cancelled: Callable[[], bool] | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> ProcessResult:
    """Run `argv` under a wall-clock deadline.

    `argv` is a list of arguments, never a command string: there is no shell
    between the caller and the child, so nothing in it can be read as shell
    syntax. `timeout` is in seconds and covers the whole run — the creation
    of the process included. A creation that stalls does not hold the caller
    past the budget plus `SPAWN_GRACE`: the run gives up on it and a
    background cleanup stops the child if it ever appears. `cancelled` is
    polled while the child runs — it is how a cancel marker reaches a
    subprocess that is already in flight.
    """
    args = _args(argv)
    seconds = _seconds(timeout)
    loop = asyncio.get_running_loop()
    # The deadline covers the whole invocation, process creation included: the
    # child never gets a fresh budget after a slow start.
    deadline = loop.time() + seconds
    started = loop.time()
    task = asyncio.current_task()
    # The run says what it owns before the child exists: the lifecycle owner
    # cancels this task on a SIGTERM, and the cleanup below is what stops the
    # child. The creation itself is shielded, so a cancellation that lands
    # while the child is being made cannot lose it.
    with coordinator.owning(task):
        try:
            proc = await _spawn_guarded(args, env=env, cwd=cwd, give_up_at=deadline + SPAWN_GRACE)
        except _Stalled:
            raise _stalled(args, seconds, deadline, loop) from None
        created = loop.time()
        collect = asyncio.ensure_future(_collect_output(proc))
        if created >= deadline:
            # The budget was gone before the child was even up. The run is
            # over; the child is stopped at once rather than given a deadline
            # of its own.
            returncode, signalled = await _stop(proc, collect)
            raise ProcessTimeout(
                f"{args[0]} timed out after {seconds:.1f}s"
                f"{_overran(created - started, seconds)}"
                f"{_stopped(returncode, signalled, was='and was killed')}",
                pid=proc.pid,
                returncode=returncode,
            ) from None
        try:
            stdout, stderr = await _collect(proc, collect, deadline, cancelled)
        except _Deadline:
            returncode, signalled = await _stop(proc, collect)
            raise ProcessTimeout(
                f"{args[0]} timed out after {seconds:.1f}s"
                f"{_stopped(returncode, signalled, was='and was killed')}",
                pid=proc.pid,
                returncode=returncode,
            ) from None
        except _CancelFlag:
            returncode, signalled = await _stop(proc, collect)
            raise ProcessCancelled(
                f"{args[0]} was cancelled{_stopped(returncode, signalled, was=' and killed')}; "
                "whether it had already submitted is unknown",
                pid=proc.pid,
                returncode=returncode,
            ) from None
        except asyncio.CancelledError:
            # The caller cancelled the task. The child still has to be reaped,
            # and the cancellation is re-raised afterwards.
            await _stop(proc, collect)
            raise
        except ProcessWaitError:
            await _stop(proc, collect)
            raise
        except BaseException:
            # Anything else — a cancel callback that raises, a `KeyboardInterrupt`
            # from a Ctrl-C, a bug of ours — must not leave the child running
            # behind our back: it would keep working on the shared browser
            # after this invocation is gone. The original error is what the
            # caller gets; the cleanup happens first.
            await _stop(proc, collect)
            raise
        code = proc.returncode
        if code is None:
            await _stop(proc, collect)
            raise ProcessWaitError("the child ended without an exit status")
        if code != 0:
            raise ProcessFailed(
                f"{args[0]} failed (exit {code}): {_detail(stdout, stderr)}",
                returncode=code,
                stdout=stdout,
                stderr=stderr,
            )
        return ProcessResult(argv=args, exit_code=code, stdout=stdout, stderr=stderr)


def _args(argv: Sequence[str]) -> tuple[str, ...]:
    """The argument vector. A command string is refused: there is no shell."""
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence of arguments, not a command string")
    args = tuple(str(arg) for arg in argv)
    if not args:
        raise ValueError("argv must not be empty")
    return args


def _seconds(timeout: float) -> float:
    """The deadline in seconds. It has to be a real number of seconds.

    A deadline that is not finite is not a deadline: `inf` would never expire
    and `nan` compares false against everything, so both would turn the
    deadline off without saying so. A caller that passes one has made a
    mistake, and a mistake is worth a loud error.
    """
    value = float(timeout)
    if not math.isfinite(value):
        raise ValueError(f"timeout must be a finite number of seconds, not {timeout!r}")
    return max(value, MIN_TIMEOUT)


async def _spawn_guarded(
    args: tuple[str, ...],
    *,
    env: Mapping[str, str] | None,
    cwd: str | os.PathLike[str] | None,
    give_up_at: float | None = None,
) -> asyncio.subprocess.Process:
    """Start the child, survive a cancellation, and bound a stalled creation.

    The creation of the child is the one moment when the parent may hold a
    running process it cannot yet stop: a SIGTERM to the parent cancels the
    run, and the cancellation can be delivered while the child is being
    created. The child would then be left driving the shared browser with
    nobody watching. The spawn is therefore shielded: it finishes even when
    the wait for it is cancelled, and whatever it produced is stopped before
    the cancellation is re-raised — a child that exists is a child we own.

    Shielded is not unbounded (#38): once `give_up_at` (the budget plus
    `SPAWN_GRACE`) has passed, the caller stops waiting and gets
    `_Stalled` — the global lock it holds goes with it. The creation keeps
    running in the background, and the child it produces is stopped by
    `_abandon` the moment it exists. A caller that gives up does not give up
    ownership.

    A cancellation is bounded the same way, and for the same reason (#36,
    #38): the run is cancelled by a SIGTERM, and a caller that then waits out
    a stalled creation would hold the shutdown — and the lock — for as long
    as the creation does. So the cancellation gets `SPAWN_GRACE` of its own:
    a creation that finishes inside it is stopped and reaped before the
    cancellation continues; one that does not is handed to `_abandon` and the
    cancellation continues. Either way the child is stopped, and the caller
    is never held past the bound.
    """
    spawn = asyncio.ensure_future(_spawn(args, env=env, cwd=cwd))
    while not spawn.done():
        try:
            await asyncio.wait({spawn}, timeout=_until(give_up_at))
        except asyncio.CancelledError:
            # The child has to be reachable before the cancellation continues
            # — but not at the price of an unbounded wait. The bound is the
            # grace of this moment, not what is left of the run's budget: a
            # cancelled run is not owed another budget, and holding the
            # shutdown for one is the hole this closes.
            try:
                proc = await _settle_within(spawn, SPAWN_GRACE)
            except asyncio.CancelledError:
                # A second cancellation does not shorten the first one's job:
                # the child still has to be accounted for.
                _abandon(spawn)
                raise
            if proc is not None:
                await _stop(proc, asyncio.ensure_future(_collect_output(proc)))
            else:
                _abandon(spawn)
            raise
        late = give_up_at is not None and asyncio.get_running_loop().time() >= give_up_at
        if late and not spawn.done():
            _abandon(spawn)
            raise _Stalled from None
    if spawn.cancelled():
        raise ProcessSpawnError(f"could not start {args[0]!r}: the creation was cancelled")
    try:
        return spawn.result()
    except ProcessSpawnError:
        raise
    except Exception as exc:
        raise ProcessSpawnError(f"could not start {args[0]!r}: {exc}") from exc


async def _settle_within(
    task: asyncio.Task[asyncio.subprocess.Process], timeout: float | None
) -> asyncio.subprocess.Process | None:
    """`_settle`, but bounded: `None` when the creation outlasted `timeout`.

    `timeout=None` means "no bound", which is what a caller with no deadline
    asks for. The task itself is not cancelled either way: the child it
    produces is still ours, and `_abandon` takes it from here.
    """
    settle = asyncio.ensure_future(_settle(task))
    done, _ = await asyncio.wait({settle}, timeout=timeout)
    if settle in done:
        return settle.result()
    return None


def _until(give_up_at: float | None) -> float | None:
    """How long to wait for one look at the creation. `None` is 'until done'."""
    if give_up_at is None:
        return None
    return max(give_up_at - asyncio.get_running_loop().time(), 0.0)


def _abandon(spawn: asyncio.Task[asyncio.subprocess.Process]) -> None:
    """Stop a child that is created after the caller gave up on it.

    The creation is still running: a caller that returned on time does not
    give up ownership of what it produces. The child is stopped and reaped as
    soon as it exists, on a task of its own — the caller is already gone.

    The cleanup is registered with the lifecycle owner, so a shutdown that
    arrives in the meantime waits for it: returning the caller on time must
    not turn into exiting the parent before the child is stopped.
    """
    later: set[asyncio.Task[Any]] = set()

    def stop_it(task: asyncio.Task[asyncio.subprocess.Process]) -> None:
        # A creation that failed or was cancelled produced nothing to stop.
        if task.cancelled() or task.exception() is not None:
            return
        proc = task.result()
        cleanup = task.get_loop().create_task(
            _stop(proc, asyncio.ensure_future(_collect_output(proc)))
        )
        later.add(cleanup)
        cleanup.add_done_callback(later.discard)
        # The header of the shutdown waits for it: the child is still ours,
        # and the host must not shut down over its head.
        coordinator.defer(cleanup)

    spawn.add_done_callback(stop_it)


def _stalled(
    args: tuple[str, ...], seconds: float, deadline: float, loop: asyncio.AbstractEventLoop
) -> ProcessTimeout:
    """The error for a run whose child never came up in time.

    It has to be told apart from an ordinary deadline: the budget was not
    kept, the creation is what overran it, and the child had not run when the
    caller gave up. Whether anything was submitted is still `unknown`, not
    `no`: the creation may yet produce a child, and that child is stopped the
    moment it exists — but it existed, and what it managed to do before the
    signal is not something this adapter can see (§38).
    """
    overrun = loop.time() - deadline
    return ProcessTimeout(
        f"{args[0]} timed out after {seconds:.1f}s: the process was never created"
        f" ({overrun:.1f}s past the budget plus the {SPAWN_GRACE:.1f}s grace,"
        " and it was given up on; the child will be stopped if it appears)",
        submitted=Submitted.unknown,
    )


async def _settle(task: asyncio.Task[Any]) -> asyncio.subprocess.Process | None:
    """Wait for a task to finish, whatever cancels us meanwhile.

    The child has to be reachable: a cancellation that arrives while we wait
    must not leave the task unfinished and the process unreferenced.
    """
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if task.done() and not task.cancelled():
        with contextlib.suppress(Exception):
            return task.result()
    return None


async def _spawn(
    args: tuple[str, ...],
    *,
    env: Mapping[str, str] | None,
    cwd: str | os.PathLike[str] | None,
) -> asyncio.subprocess.Process:
    """Start the child. A failure to start is its own error."""
    kwargs: dict[str, Any] = {}
    if env is not None:
        kwargs["env"] = dict(env)
    if cwd is not None:
        kwargs["cwd"] = os.fspath(cwd)
    # Its own session: the child's life belongs to this call, and a Ctrl-C
    # aimed at the terminal must not reach past the deadline.
    kwargs["start_new_session"] = True
    try:
        return await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **kwargs,
        )
    except (OSError, ValueError) as exc:
        # ValueError is what an argument vector with an embedded null byte
        # gets; it is a spawn failure like any other.
        raise ProcessSpawnError(f"could not start {args[0]!r}: {exc}") from exc


async def _collect(
    proc: asyncio.subprocess.Process,
    collect: asyncio.Task[tuple[str, str]],
    deadline: float,
    cancelled: Callable[[], bool] | None,
) -> tuple[str, str]:
    """Wait for the child, watching the deadline and the cancel flag.

    The deadline covers the output collection: a child that fills a pipe and
    then goes quiet has not finished, it has only stopped talking. It is
    checked when the result is taken, so a late event loop cannot turn a
    deadline that has passed into a success.

    The deadline is the caller's, counted from the start of the invocation,
    not from here: what is left of the budget is what the child gets.
    """
    loop = asyncio.get_running_loop()
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise _Deadline
        done, _ = await asyncio.wait({collect}, timeout=min(remaining, POLL))
        if collect in done:
            # The deadline is checked when the result is taken, not when the
            # child exited: a late event loop must not turn a deadline that
            # has passed into a success.
            if loop.time() >= deadline:
                raise _Deadline
            break
        if cancelled is not None and cancelled():
            raise _CancelFlag
    try:
        return collect.result()
    except Exception as exc:
        raise ProcessWaitError(f"could not be waited for: {exc}") from exc


async def _collect_output(proc: asyncio.subprocess.Process) -> tuple[str, str]:
    """The child's output and its exit status, with the memory use bounded.

    The pipes are drained here instead of by `communicate()`, because
    `communicate()` buffers everything the child writes before anything looks
    at it: a runaway child would fill our memory before the deadline could
    stop it. Here at most `MAX_OUTPUT` bytes of each stream are kept, and the
    rest is drained and dropped so the child never blocks on a full pipe.
    """
    stdout, stderr = await asyncio.gather(
        _drain(proc.stdout, MAX_OUTPUT),
        _drain(proc.stderr, MAX_OUTPUT),
    )
    await proc.wait()
    return stdout, stderr


async def _drain(stream: asyncio.StreamReader | None, cap: int) -> str:
    """Read a pipe to its end, keeping at most `cap` bytes in memory."""
    if stream is None:
        return ""
    kept = bytearray()
    truncated = False
    while True:
        chunk = await stream.read(_CHUNK)
        if not chunk:
            break
        room = cap - len(kept)
        if room > 0:
            kept.extend(chunk[:room])
        if len(chunk) > room:
            truncated = True
    text = bytes(kept).decode("utf-8", errors="replace")
    if truncated:
        text += "\n[the output was cut at 4 MiB]\n"
    return text


async def _stop(
    proc: asyncio.subprocess.Process, collect: asyncio.Task[tuple[str, str]]
) -> tuple[int | None, bool]:
    """Stop the child this call started and reap it.

    Terminate, a bounded grace period, then kill and reap. The shared
    browser is not in this: only the process whose handle we hold.

    The first value is the child's exit status, or `None` when the child
    could not be confirmed reaped — it may still be running, and the caller
    has to say so rather than claim a cleanup that did not happen. The
    second says whether the child was signalled at all: a child that had
    already exited is never signalled, and "was killed" would be a lie
    about it.
    """
    signalled = await _shielded(_reap(proc, collect))
    return proc.returncode, signalled


async def _reap(proc: asyncio.subprocess.Process, collect: asyncio.Task[tuple[str, str]]) -> bool:
    """Terminate, wait out the grace period, kill, reap, drain. Bounded.

    Returns whether the child was signalled.
    """
    signalled = False
    if proc.returncode is None:
        signalled = True
        with contextlib.suppress(OSError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), TERM_GRACE)
        except TimeoutError:
            # It ignored the terminate. Now it gets killed.
            with contextlib.suppress(OSError):
                proc.kill()
            # The kill is not a promise: a child that does not come back may
            # still be running. `_stop` sees that (`returncode` stays `None`)
            # and says so, instead of reporting a cleanup that did not happen.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), REAP_WAIT)
    # The output is collected too, but the child is gone: something that
    # inherited the pipe must not keep the cleanup waiting.
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(asyncio.shield(collect), REAP_WAIT)
    if not collect.done():
        collect.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await collect
    _close_pipes(proc)
    return signalled


def _overran(creation: float, seconds: float) -> str:
    """Say that the child came up after its budget was gone.

    The deadline cannot interrupt the creation of the process, so the child
    is stopped the moment it exists; what the caller is owed is the truth
    about the budget, not a timeout reported as if the budget had held.
    """
    if creation <= seconds:
        return ""
    return f"; the creation of the child took {creation:.1f}s, past the {seconds:.1f}s budget"


def _stopped(returncode: int | None, signalled: bool, *, was: str) -> str:
    """What to say about the child after the cleanup, and only what we know.

    `was` is the phrase for the clean case. A child we could not confirm
    reaped may still be running, and a child that had already exited was
    never signalled: the message says that instead of claiming a cleanup
    that did not happen.
    """
    if returncode is None:
        return "; it was signalled but could not be confirmed reaped and may still be running"
    if not signalled:
        return "; it had already exited, and the run was stopped"
    return f" {was}"


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    """Close the pipes nobody reads any more.

    A descendant that inherited the write end keeps the pipe open after the
    child is gone, so the read end has to be closed by us — otherwise the
    transport is still there when the event loop goes, and it complains.
    """
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.close()


async def _shielded[T](coro: Coroutine[Any, Any, T]) -> T:
    """Run `coro` to the end, even if the caller is cancelled meanwhile.

    The child has to be reaped; a cancellation that arrives during the
    cleanup must not skip it. The cleanup is bounded, so this cannot hang.
    A cancellation seen here is re-raised afterwards: it outranks whatever
    the caller was about to report.
    """
    task = asyncio.ensure_future(coro)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    result: T | None = None
    if task.done() and not task.cancelled():
        with contextlib.suppress(Exception):
            result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return cast(T, result)


def _detail(stdout: str, stderr: str) -> str:
    """What a failed child said: the last lines of stderr, or of stdout."""
    tail = [line for line in stderr.splitlines() if line.strip()][-3:]
    detail = " / ".join(tail) if tail else stdout.strip()
    return detail[:300]
