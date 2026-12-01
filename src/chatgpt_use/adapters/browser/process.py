"""The one way this tool runs a subprocess: a real deadline and a clean kill.

Issue #2 (parent #21). The Rust port had a timeout argument that was ignored
and a blocking wait, so a wedged `chrome-use` could hold a whole turn — and
with it the global ChatGPT lock — hostage. This module is the replacement,
and every `chrome-use` invocation goes through it.

The rules, in one place:

- **One deadline.** It covers the whole invocation — the creation of the
  process included — and the child's whole life, the output collection
  included, not just the wait for the exit status. A child that was started
  late does not get a fresh budget. The deadline *accounts* for the creation
  but cannot interrupt it: the creation is shielded, so a spawn that stalls
  overruns the budget instead of being cancelled halfway — and the timeout
  error says how far it overran.
- **One cleanup path.** On every exit after the spawn — a timeout, a
  cancellation, or an unexpected error — the child *this call spawned* is
  terminated, given a bounded grace period, killed if it is still there, and
  reaped. Nothing else is signalled: not the shared Chrome, not the browser
  daemon, not the profile, not another session's tab. The one other signal
  is the parent's own: at the end of a shutdown bridge the parent sends
  itself the SIGTERM it was sent, so its exit status still says why it
  stopped.
- **The parent cannot be shut down over the child's head.** A SIGTERM to the
  parent becomes a cancellation of the run, so the child is stopped and
  reaped before the parent dies; the child sits in its own session, so a
  signal aimed at the parent's process group never reaches it. The bridge
  goes up *before* the child is created, and the creation itself survives a
  cancellation: a child that exists is a child we stop. The handler is the
  process's, so concurrent runs share it: one that finishes early cannot
  take the bridge away from a run that still owns a child.
- **The promise has a boundary, and it is the same on every platform.** The
  child is stopped when the parent is stopped in a way the parent can
  observe: a SIGTERM on POSIX, a Ctrl-C anywhere. A stop the process cannot
  observe — a POSIX SIGKILL, a Windows `TerminateProcess` — leaves the child
  behind on every platform; this adapter installs no Windows shutdown
  handler, so a forced `TerminateProcess` reaches no code at all.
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
import signal
import threading
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from ...domain.errors import AppError, ErrorKind, Submitted

__all__ = [
    "MAX_OUTPUT",
    "MIN_TIMEOUT",
    "POLL",
    "REAP_WAIT",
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

#: How much of a child's output is kept in memory, per stream. The rest is
#: drained and dropped, so a runaway child cannot eat our memory.
MAX_OUTPUT = 4 * 1024 * 1024

#: How much of a pipe is read at a time.
_CHUNK = 64 * 1024

#: The shortest deadline that is still a deadline.
MIN_TIMEOUT = 0.1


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
        self, message: str, *, pid: int | None = None, returncode: int | None = None
    ) -> None:
        super().__init__(ErrorKind.timeout, message)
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


#: The signal handler belongs to the process, not to one run: a handler is
#: process-wide, so two concurrent runs would fight over it. The ownership is
#: therefore process-wide too — one registration, counted. Every run that owns
#: a child registers its task here; a SIGTERM cancels all of them, and the last
#: one out gives the handler back and dies of the signal.
_SHUTDOWN_TASKS: list[asyncio.Task[Any] | None] = []

#: The handler that was installed before the first run took over.
_SHUTDOWN_PREVIOUS: Any = None

#: Whether the parent was told to stop.
_SHUTDOWN_SIGNALLED = False


def _on_term(_signum: int, _frame: object) -> None:
    """A SIGTERM to the parent: stop every child we own, then die.

    The handler cancels the runs that own a child, so each of them cleans
    up the child it started. The parent dies of the signal once the last of
    them is done — not before, or a sibling's child would be left running.
    """
    global _SHUTDOWN_SIGNALLED
    _SHUTDOWN_SIGNALLED = True
    for task in list(_SHUTDOWN_TASKS):
        if task is not None:
            task.cancel()


def _install_shutdown(task: asyncio.Task[Any] | None) -> bool:
    """Register the run that owns a child, and take the signal handler.

    The first run installs the handler and remembers what was there before;
    every later run joins the one that is already installed. The handler is
    given back only when the last run is done, so a run that finishes early
    cannot take the bridge away from a run that still owns a child.

    Returns whether the handler is ours.
    """
    global _SHUTDOWN_PREVIOUS
    if os.name == "nt" or threading.current_thread() is not threading.main_thread():
        # shortcut: on Windows a hard-killed parent leaves the child
        # behind — TerminateProcess runs no handler, and the only Windows
        # mechanism that would stop it (a job object with kill-on-close)
        # would take the session daemon with it; upgrade when the channel
        # (#15) owns the signal wiring and the daemon's ownership is settled
        return False
    _SHUTDOWN_TASKS.append(task)
    if len(_SHUTDOWN_TASKS) > 1:
        # The handler is installed already, and it is ours.
        return True
    try:
        _SHUTDOWN_PREVIOUS = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_term)
    except (OSError, ValueError):
        _SHUTDOWN_PREVIOUS = None
        _SHUTDOWN_TASKS.clear()
        return False
    return True


def _release_shutdown(task: asyncio.Task[Any] | None) -> None:
    """Give the signal handler back when the last child-owning run is done."""
    global _SHUTDOWN_PREVIOUS
    if task in _SHUTDOWN_TASKS:
        _SHUTDOWN_TASKS.remove(task)
    if _SHUTDOWN_TASKS:
        # Another run still owns a child: the handler stays ours.
        return
    if _SHUTDOWN_PREVIOUS is not None:
        with contextlib.suppress(OSError, ValueError):
            signal.signal(signal.SIGTERM, _SHUTDOWN_PREVIOUS)
        _SHUTDOWN_PREVIOUS = None
    _die_of_the_signal()


def _die_of_the_signal() -> None:
    """Exit the way the signal asked: the default disposition, then the signal.

    Only when the signal is what stopped us. A cancellation from anywhere
    else is the caller's business, not ours.
    """
    if not _SHUTDOWN_SIGNALLED:
        return
    with contextlib.suppress(OSError, ValueError):
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGTERM)


class _ParentShutdown:
    """A SIGTERM to the parent stops the child instead of orphaning it.

    The child sits in its own session, so a signal aimed at the parent's
    process group never reaches it: without this, `kill` of the parent would
    leave the chrome-use child running, driving the shared browser after we
    are gone. The handler cancels the run — the cleanup that follows is the
    one a timeout gets — and the parent then dies of the signal it was sent,
    so its exit status still says why.

    Only SIGTERM is handled. A Ctrl-C reaches us as a cancellation of the
    task (`asyncio.run` does that) or as a `KeyboardInterrupt`, and both
    clean the child up on their own.

    The bridge is up before the child exists, and the creation of the child
    is shielded against a cancellation: a child that was created is a child
    we own, so it is stopped before the cancellation is re-raised.

    The handler is the process's, not this run's: concurrent runs share one
    registration and one handler (`_install_shutdown`).

    A stop the process cannot observe is out of reach on every platform: a
    POSIX SIGKILL runs no handler, and a Windows `TerminateProcess` runs no
    handler either — this adapter installs no Windows shutdown handler, so a
    forced stop reaches no code at all. The guarantee is therefore the same
    everywhere: the child is stopped when the parent is stopped observably,
    and left behind when it is not.
    """

    def __init__(self, task: asyncio.Task[Any] | None) -> None:
        self._task = task
        self._installed = False

    def __enter__(self) -> _ParentShutdown:
        self._installed = _install_shutdown(self._task)
        return self

    def __exit__(self, *_exc: object) -> None:
        if not self._installed:
            return
        self._installed = False
        # The run is done with the handler: the last one out gives it back,
        # and the parent dies of the signal — on every exit path, so the
        # exit status says why it stopped.
        _release_shutdown(self._task)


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
    of the process included. The creation itself cannot be interrupted: it
    is shielded, so a creation that stalls holds the call past its budget,
    and the timeout error says how far it overran. `cancelled` is polled
    while the child runs — it is how a cancel marker reaches a subprocess
    that is already in flight.
    """
    args = _args(argv)
    seconds = _seconds(timeout)
    loop = asyncio.get_running_loop()
    # The deadline covers the whole invocation, process creation included: the
    # child never gets a fresh budget after a slow start.
    deadline = loop.time() + seconds
    started = loop.time()
    # The shutdown bridge goes up before the child exists: a SIGTERM that
    # arrives while the child is being created must find the cleanup waiting
    # for it, not the default disposition. The creation itself is shielded
    # against the cancellation that signal causes.
    shutdown = _ParentShutdown(asyncio.current_task())
    with shutdown:
        proc = await _spawn_guarded(args, env=env, cwd=cwd)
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
) -> asyncio.subprocess.Process:
    """Start the child, and survive a cancellation that lands while it starts.

    The creation of the child is the one moment when the parent may hold a
    running process it cannot yet stop: a SIGTERM to the parent cancels the
    run, and the cancellation can be delivered while the child is being
    created. The child would then be left driving the shared browser with
    nobody watching.

    The spawn is therefore shielded: it finishes even when the wait for it
    is cancelled. Whatever it produced is then stopped before the
    cancellation is re-raised — a child that exists is a child we own.
    """
    spawn = asyncio.ensure_future(_spawn(args, env=env, cwd=cwd))
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        proc = await _settle(spawn)
        if proc is not None:
            await _stop(proc, asyncio.ensure_future(_collect_output(proc)))
        raise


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
    if os.name != "nt":
        # Its own session: the child's life belongs to this call, and a
        # Ctrl-C aimed at the terminal must not reach past the deadline.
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
    """Say that the creation of the child ran past the deadline.

    The deadline cannot interrupt the creation of the process — the creation
    is shielded, so a child that exists is a child we can stop. A creation
    that stalls therefore holds the caller past its budget, and the error
    says so instead of reporting a timeout as if the budget had been kept.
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
