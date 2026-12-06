"""Bounded process output, shared by every adapter that starts a subprocess.

One mechanism, because the review found the same defect in three places: `git`,
`ripgrep` and the shell all captured a child's whole output into memory and
*then* applied a limit. A large `git diff`, a chatty search or a runaway command
therefore cost memory proportional to its output, not to the cap.

The limit is applied while the pipe is read: both streams are drained on their
own threads into capped buffers, and a child that cannot be drained blocks, so
both pipes are always read.

Two things this module is careful about, both from review:

- **Units are BYTES.** The cap counts bytes on the wire and is reported in
  bytes. "Characters" of UTF-8 and bytes are different numbers, and a limit
  that does not say which is which cannot be checked against the memory it
  claims to bound. Text is decoded only after the capture.
- **A CLI killed by its own deadline is not the same as one that exited with a
  code.** `End` names the five ways a run can finish, so a caller never has to
  infer "timed out" from an exit status that a child could also have chosen.
"""

from __future__ import annotations

import contextlib
import enum
import os
import select
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_CAP",
    "End",
    "ProcessResult",
    "WaitResult",
    "drain",
    "kill_tree",
    "run_bounded",
    "wait_bounded",
]

#: How many BYTES of one stream are kept by default.
DEFAULT_CAP = 1_000_000

#: How often a wait loop checks its deadline and its cancel flag.
_POLL = 0.05

#: How long a drain thread waits for the pipe to become readable, in
#: milliseconds.
#:
#: The reader polls instead of blocking in a read: a pipe a descendant keeps
#: open would hold a blocking read for as long as that descendant lives, and
#: the thread that holds it would never end (review R11). A poll bounds the
#: wait, so a reader can always be told to stop.
_READ_POLL_MS = 200

#: How long the drain threads get to reach EOF once the child has exited.
#:
#: A grandchild that inherited the pipe keeps it open after its parent is gone,
#: so `read()` never returns EOF and a plain `join()` waits for a pipe nobody
#: will close. The read ends are ours: after this grace we kill the group and
#: close them, which is what turns "waits forever" into "waits a moment".
DRAIN_GRACE = 2.0


class End(enum.Enum):
    """How a bounded run finished.

    Five outcomes, because a caller has to tell them apart and none of them is
    derivable from another:

    - `exited` — the child chose to stop; `returncode` is its own.
    - `timed_out` — the deadline killed it; the returncode is ours, not its.
    - `cancelled` — the caller's flag killed it.
    - `capped` — the output cap killed it: the text is a prefix.
    - `pipe_held` — the child exited but a descendant held the pipe; the text
      is what arrived before the grace ran out.
    """

    exited = "exited"
    timed_out = "timed_out"
    cancelled = "cancelled"
    capped = "capped"
    pipe_held = "pipe_held"

    @property
    def killed(self) -> bool:
        """Did WE stop the child, rather than it stopping itself?"""
        return self is not End.exited

    @property
    def complete(self) -> bool:
        """Is the captured text the whole output?"""
        return self is End.exited


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """What a bounded run produced.

    `stdout`/`stderr` are the captured text; `captured_bytes` is how much of it
    there is, in the unit the cap is expressed in.
    """

    returncode: int
    stdout: str
    stderr: str
    end: End = End.exited
    captured_bytes: int = 0

    @property
    def truncated(self) -> bool:
        """The BYTE CAP was hit: the text is a prefix of the output.

        One meaning, because a caller deciding whether to report "the output hit
        its 1 MB limit" cannot act on "a descendant left the pipe open" — the
        remedies differ. `pipe_held` is a late EOF, not a limit, and it has its
        own place in `end`: reviews R8 and R10 both found the two folded
        together, once in `ShellResult` and once here.
        """
        return self.end is End.capped

    @property
    def partial(self) -> bool:
        """The text is a prefix of the output, for ANY reason.

        The honest question for most callers is this one, not `truncated`: a
        `git diff` read through a cap and a `git diff` cut short because a
        descendant held the pipe are both incomplete answers, and a caller that
        hands either back unlabelled claims completeness. `truncated` adds the
        narrower "which kind" on top.
        """
        return self.end in (End.capped, End.pipe_held)

    @property
    def stopped(self) -> bool:
        """We killed the child (deadline, cancel or cap)."""
        return self.end.killed


def _await(
    proc: subprocess.Popen[Any],
    *,
    timeout: float | None,
    cancelled: threading.Event | None,
    out: _Drain,
    err: _Drain | None,
    poll: float,
) -> tuple[int, End]:
    """Poll to the child's exit, then settle the pipes. The ONE wait lifecycle.

    Both entry points come through here: `run_bounded`, which starts its own
    child, and `wait_bounded`, which waits on one the shell started. The
    deadline, the cancel flag, the cap verdict, the process-tree kill, the
    bounded drain and the "a descendant still holds the pipe" outcome are
    therefore one implementation — a fix to any of them cannot land in one path
    and miss the other (review R7). A second copy of this loop is exactly how
    the shell ended up with an unbounded `join()`.
    """
    deadline = None if not timeout or timeout <= 0 else time.monotonic() + timeout
    end = End.exited
    while True:
        code = proc.poll()
        if code is not None:
            break
        if cancelled is not None and cancelled.is_set():
            end = End.cancelled
        elif deadline is not None and time.monotonic() >= deadline:
            end = End.timed_out
        elif out.truncated or (err is not None and err.truncated):
            # The cap is the point of this call: stop the child rather than
            # keep draining output nobody will read.
            end = End.capped
        if end is not End.exited:
            kill_tree(proc)
            code = proc.wait()
            break
        time.sleep(poll)

    # The child is gone, but a DESCENDANT may still hold the pipe. Wait a
    # bounded time for EOF, then stop the tree and take the read ends away so
    # the readers cannot block for ever on a pipe nobody will close.
    if not _settle(out, err):
        kill_tree(proc)
        for reader in (out, err):
            if reader is not None:
                reader.close()
        _settle(out, err)
        if end is End.exited:
            end = End.pipe_held
    # The child is gone and nobody reads the pipes again, so the read ends are
    # closed HERE: left to the garbage collector, they are closed at an
    # unpredictable moment and warn about it on the way out (which pytest
    # turns into a failure under the strict warning policy).
    for reader in (out, err):
        if reader is not None:
            reader.close()
    # A fast child can finish before the wait loop ever observes the cap, so the
    # drains' own verdict decides this — not the loop's. Without it, a run that
    # printed 5 KB into a 100-byte cap reported `exited` and `truncated: False`
    # while handing back an obviously cut prefix.
    if end is End.exited and (out.truncated or (err is not None and err.truncated)):
        end = End.capped
    return code, end


def run_bounded(
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    stdin: str | bytes | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
    cancelled: threading.Event | None = None,
    cap: int = DEFAULT_CAP,
    merge_stderr: bool = False,
    pass_fds: Sequence[int] = (),
) -> ProcessResult:
    """Run `argv`, keeping at most `cap` BYTES of each stream.

    `merge_stderr` sends stderr into stdout, for a child whose output is one
    interleaved log (a shell command's progress, say).

    `pass_fds` keeps descriptors open in the child, which is how a caller hands
    it an ALREADY-VERIFIED directory (`/proc/self/fd/N`) instead of a path it
    would have to re-walk — the difference between a caller that checked the
    tree and one that hopes it is the same tree (review R15).
    """
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT if merge_stderr else subprocess.PIPE,
    }
    if cwd is not None:
        kwargs["cwd"] = str(cwd)
    if env is not None:
        kwargs["env"] = dict(env)
    # Its own session, so the whole tree dies with one signal.
    kwargs["start_new_session"] = True
    if pass_fds:
        kwargs["pass_fds"] = tuple(pass_fds)
    try:
        proc = subprocess.Popen(argv, **kwargs)  # noqa: S603 - an explicit argv
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"{argv[0]} is not installed") from exc

    out = _Drain(proc.stdout, cap)
    err = None if merge_stderr else _Drain(proc.stderr, cap)
    out.start()
    if err is not None:
        err.start()
    if stdin is not None:
        _feed(proc, stdin)

    code, end = _await(proc, timeout=timeout, cancelled=cancelled, out=out, err=err, poll=_POLL)
    return ProcessResult(
        returncode=code,
        stdout=out.text(),
        stderr="" if err is None else err.text(),
        end=end,
        captured_bytes=out.size + (0 if err is None else err.size),
    )


#: The outcome of waiting on a child somebody else started.
@dataclass(frozen=True, slots=True)
class WaitResult:
    """What waiting on an already-started child produced."""

    returncode: int
    stdout: str
    stderr: str
    end: End


def wait_bounded(
    proc: subprocess.Popen[Any],
    *,
    timeout: float | None = None,
    cancelled: threading.Event | None = None,
    cap: int = DEFAULT_CAP,
    poll: float = _POLL,
) -> WaitResult:
    """Wait on a child THIS module did not start, with every guarantee run_bounded gives.

    The shell starts its own `sh` (it needs the argv, the filtered environment
    and, for the persistent mode, a wrapper script), so it cannot call
    `run_bounded`. The wait, the deadline, the cancel, the capped drain and
    the process-tree kill are NOT shell-specific, though: a second copy of
    them is how `shell.py` ended up with an unbounded `join()` and hung for
    ever when a grandchild kept the pipe open (review P1.2). Both callers now
    wait through this function, so there is one wait loop and one cleanup
    path.
    """
    out = drain(proc.stdout, cap)
    err = drain(proc.stderr, cap)
    out.start()
    err.start()
    code, end = _await(proc, timeout=timeout, cancelled=cancelled, out=out, err=err, poll=poll)
    return WaitResult(returncode=code, stdout=out.text(), stderr=err.text(), end=end)


def _settle(*readers: _Drain | None) -> bool:
    """Give the readers `DRAIN_GRACE` to finish. False when one is still stuck."""
    stop = time.monotonic() + DRAIN_GRACE
    for reader in readers:
        if reader is None:
            continue
        reader.join(max(0.0, stop - time.monotonic()))
    return all(reader is None or not reader.is_alive() for reader in readers)


def kill_tree(proc: subprocess.Popen[Any]) -> None:
    """Kill the child and everything it started, then reap it.

    `start_new_session` made the child a group leader, so its pid is the id of
    the group holding every descendant. Linux-only: there is no `taskkill`
    branch to keep in step.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # The group is already gone, or we may not signal it: fall back to the
        # single process so a refunded pid cannot hang the caller.
        proc.kill()


def _feed(proc: subprocess.Popen[Any], stdin: str | bytes) -> None:
    """Write stdin from a thread, so a child that reads late cannot deadlock."""
    payload = stdin.encode() if isinstance(stdin, str) else stdin

    def write() -> None:
        stream = proc.stdin
        if stream is None:
            return
        try:
            stream.write(payload)
        except (BrokenPipeError, OSError):
            # The child exited without reading; that is its choice.
            return
        finally:
            with contextlib.suppress(BrokenPipeError, OSError):
                stream.close()

    threading.Thread(target=write, daemon=True).start()


def drain(stream: Any, cap: int) -> _Drain:
    """A reader for one pipe, exposed for the callers that own the process."""
    return _Drain(stream, cap)


class _Drain(threading.Thread):
    """Read one pipe to a capped buffer, so the child never blocks on a full pipe.

    The reader POLLS the descriptor instead of blocking in a read. A pipe a
    descendant keeps open would hold a blocking read for as long as that
    descendant lives, and the thread that holds it would never end — so the
    caller would wait for ever, and the process would keep a thread and a
    descriptor it can never reclaim (review R11). A poll bounds the wait: the
    reader can always be told to stop, and it ends.
    """

    def __init__(self, stream: Any, cap: int) -> None:
        super().__init__(daemon=True, name="chatgpt-use-drain")
        self._stream = stream
        self._cap = cap
        self._chunks: list[bytes] = []
        self.size = 0
        self.truncated = False
        self._stopping = threading.Event()
        self._close_lock = threading.Lock()

    def close(self) -> None:
        """Tell the reader to stop, and take the pipe away once it is gone.

        The buffered object's own `close()` waits for the lock that `read()`
        holds, so closing it while the reader is inside `read()` waits for
        that read to end — for ever, when a descendant holds the pipe. And
        closing the DESCRIPTOR does not interrupt a read that is already
        running: the syscall keeps its own reference to the open file
        description, so the reader stays blocked either way. The flag is
        what works: the reader notices it within one poll, closes the pipe
        itself and ends.
        """
        self._stopping.set()
        with self._close_lock:
            if self.is_alive():
                # The reader owns the stream until it ends; it closes it.
                return
            stream = self._stream
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()

    def run(self) -> None:
        try:
            self._read()
        finally:
            # The reader owns the stream: it closes it here, so a pipe nobody
            # reads any more is closed at a moment we know, not at an
            # unpredictable one (which warns about it on the way out).
            with self._close_lock:
                stream = self._stream
                if stream is not None:
                    with contextlib.suppress(OSError, ValueError):
                        stream.close()

    def _read(self) -> None:
        stream = self._stream
        if stream is None:
            return
        # The descriptor, not the buffered object: the buffer would make
        # `read()` wait for a full block, and its lock is what a close from
        # another thread would have to wait for.
        fd = stream.fileno()
        # `poll`, not `select`: select refuses a descriptor above 1024, and
        # this process may well hold that many.
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        while not self._stopping.is_set():
            try:
                events = poller.poll(_READ_POLL_MS)
            except OSError:
                # The descriptor was closed under us: that is the bound doing
                # its job, not an error to report.
                self.truncated = True
                return
            if not events:
                continue
            try:
                chunk = os.read(fd, 65_536)
            except OSError:
                self.truncated = True
                return
            if not chunk:
                return
            room = self._cap - self.size
            if room <= 0:
                self.truncated = True
                # Keep reading so the child is not blocked on a full pipe;
                # nothing more is kept.
                continue
            self._chunks.append(chunk[:room])
            self.size += min(len(chunk), room)
            if len(chunk) > room:
                self.truncated = True

    def text(self) -> str:
        return b"".join(self._chunks).decode("utf-8", errors="replace")
