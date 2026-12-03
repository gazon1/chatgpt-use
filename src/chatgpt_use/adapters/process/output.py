"""Bounded process output, shared by every adapter that starts a subprocess.

The review of PR #52 found the same defect in three places: `git`, `ripgrep` and
the shell all captured a child's whole output into memory and *then* applied a
limit. A large `git diff`, a chatty search or a runaway command therefore cost
memory proportional to its output, not to the cap.

The limit has to be applied while the pipe is read. This module does that: it
drains stdout and stderr on their own threads into fixed-size buffers, and when
either overflows it stops the process group and reports the result as partial.
A child that cannot be drained blocks, so both pipes are always read.

`ProcessResult` is deliberately small — a status, the two texts, and the two
flags a caller has to report honestly. It is not a process framework.
"""

from __future__ import annotations

import contextlib
import os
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
    "ProcessResult",
    "drain",
    "kill_tree",
    "run_bounded",
]

#: How much of one stream is kept by default.
DEFAULT_CAP = 1_000_000

#: How often a wait loop checks its deadline and its cancel flag.
_POLL = 0.05


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """What a bounded run produced."""

    returncode: int
    stdout: str
    stderr: str
    #: A cap was reached; the text is a prefix, not the whole output.
    truncated: bool = False
    #: The deadline or the cancel flag stopped it.
    stopped: bool = False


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
) -> ProcessResult:
    """Run `argv`, keeping at most `cap` characters of each stream.

    `merge_stderr` sends stderr into stdout, for a child whose output is one
    interleaved log (a shell command's progress, say).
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
    if os.name != "nt":
        # Its own session, so the whole tree dies with one signal.
        kwargs["start_new_session"] = True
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

    deadline = None if not timeout or timeout <= 0 else time.monotonic() + timeout
    stopped = False
    while True:
        code = proc.poll()
        if code is not None:
            break
        if (cancelled is not None and cancelled.is_set()) or (
            deadline is not None and time.monotonic() >= deadline
        ):
            stopped = True
            kill_tree(proc)
            code = proc.wait()
            break
        if out.truncated or (err is not None and err.truncated):
            # The cap is the point of this call: stop the child rather than
            # keep draining output nobody will read.
            stopped = True
            kill_tree(proc)
            code = proc.wait()
            break
        time.sleep(_POLL)

    out.join()
    if err is not None:
        err.join()
    return ProcessResult(
        returncode=code,
        stdout=out.text(),
        stderr="" if err is None else err.text(),
        truncated=out.truncated or (err is not None and err.truncated),
        stopped=stopped,
    )


def kill_tree(proc: subprocess.Popen[Any]) -> None:
    """Kill the child and everything it started, then reap it."""
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
    else:
        subprocess.run(  # noqa: S603
            ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
        )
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
    """Read one pipe to a capped buffer, so the child never blocks on a full pipe."""

    def __init__(self, stream: Any, cap: int) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._cap = cap
        self._chunks: list[bytes] = []
        self._size = 0
        self.truncated = False

    def run(self) -> None:
        if self._stream is None:
            return
        while True:
            chunk = self._stream.read(65_536)
            if not chunk:
                break
            room = self._cap - self._size
            if room <= 0:
                self.truncated = True
                # Keep reading so the child is not blocked on a full pipe;
                # nothing more is kept.
                continue
            self._chunks.append(chunk[:room])
            self._size += min(len(chunk), room)
            if len(chunk) > room:
                self.truncated = True

    def text(self) -> str:
        return b"".join(self._chunks).decode("utf-8", errors="replace")
