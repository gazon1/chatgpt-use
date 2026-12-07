"""The shell tools: one-shot and persistent.

The review of PR #52 found that cancellation did not stop a running command.
`anyio.to_thread(abandon_on_cancel=True)` stops *waiting* for the thread; the
thread keeps running, and so does the shell and everything it started. So the
shell is now killable from outside the thread:

- every command runs as a **process-group leader** (`start_new_session`), so
  the whole tree is one `killpg` away;
- a **deadline** applies to every mode, not only the persistent one;
- a `cancel` event the caller can set makes a running command die at once —
  the thread polls it and signals the group;
- output is written to files that are **capped**, and the tail is labelled
  when a cap is hit, so a chatty command cannot fill the disk or the reply.
"""

from __future__ import annotations

import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...domain.enums import PermissionMode
from ..process.output import End, wait_bounded
from .policy import filtered_env

__all__ = [
    "BASH_OUTPUT_CAP",
    "DEFAULT_BASH_TIMEOUT",
    "ShellResult",
    "persistent_shell",
    "run_oneshot",
]

#: How long a shell command may run when the caller names no limit.
DEFAULT_BASH_TIMEOUT = 300
#: How many bytes of the child's stdout *and* stderr are kept, per stream.
BASH_OUTPUT_CAP = 1_000_000
#: How often a running command checks the deadline and the cancel flag.
_POLL = 0.05


@dataclass(frozen=True, slots=True)
class ShellResult:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    #: The shell exited but a DESCENDANT kept the pipe; the text is a prefix.
    pipe_held: bool = False
    #: The deadline that stopped it, for the message.
    timeout: int = 0

    def render(self) -> str:
        # Both notes are TRAILING footers in the unified shape (review R30). The
        # timeout one used to be PREPENDED, which also made it invisible to
        # `_cap`: a timed-out result that had to be cut lost the sentence saying
        # the command was killed, so the model read a short output with no idea
        # why it was short.
        footer = ""
        if self.cancelled:
            footer = "\n[bash: FAILED — the command was cancelled and stopped.]"
        elif self.timed_out:
            footer = (
                f"\n[bash: PARTIAL — timed out after {self.timeout}s, so the command "
                "was killed; this is what it printed before that.]"
            )
        out = ""
        if self.stdout:
            out += self.stdout
        if self.stderr:
            if out and not out.endswith("\n"):
                out += "\n"
            out += "[stderr]\n" + self.stderr
        if self.pipe_held:
            # Not the cap: a process the command started outlived the shell and
            # kept stdout open, so the read stopped at the grace limit.
            # The unified footer shape (review R29 audit): `[<kind>: PARTIAL —`
            # `…]`, so `_cap` recognises this one too and it survives a cut.
            out += (
                "\n[bash: PARTIAL — a descendant of the command held stdout open "
                "after it exited, so the capture stopped early.]"
            )
        elif self.truncated:
            out += f"\n[bash: PARTIAL — output stopped at {BASH_OUTPUT_CAP} characters.]"
        out += footer
        if self.exit_code != 0 and not self.cancelled:
            out += f"\n[exit code: {self.exit_code}]"
        return out or "(no output)"


def run_oneshot(
    command: str,
    *,
    cwd: Path,
    mode: PermissionMode,
    timeout: int = DEFAULT_BASH_TIMEOUT,
    cancelled: threading.Event | None = None,
) -> ShellResult:
    """One command in a fresh platform shell, killable as a group."""
    argv = _shell_argv(command)
    env = filtered_env(mode)
    kwargs: dict[str, Any] = {"cwd": str(cwd)}
    if env is not None:
        kwargs["env"] = env
    # Its own session, so one signal reaches the whole tree.
    kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(  # noqa: S603
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
    except FileNotFoundError as exc:
        raise ValueError(f"bash: could not start a shell: {exc}") from None
    return _collect(proc, timeout=timeout, cancelled=cancelled)


def persistent_shell(
    command: str,
    *,
    cwd: Path,
    mode: PermissionMode,
    state_dir: Path,
    timeout: int = DEFAULT_BASH_TIMEOUT,
    cancelled: threading.Event | None = None,
) -> ShellResult:
    """One command in a shell whose cwd and exported env carry over.

    The state is two files (`cwd`, `env`) in the server's own directory, so the
    shell is still a fresh process per call — nothing is left running between
    calls, and a cancelled call leaves no session behind.
    """
    env = filtered_env(mode)
    kwargs: dict[str, Any] = {"cwd": str(cwd)}
    if env is not None:
        kwargs["env"] = env
    kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(  # noqa: S603
            _shell_argv(_persistent_command(command, cwd, state_dir)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **kwargs,
        )
    except FileNotFoundError as exc:
        raise ValueError(f"bash: could not start a shell: {exc}") from None
    return _collect(proc, timeout=timeout, cancelled=cancelled)


def _shell_argv(command: str) -> list[str]:
    """The argv of one shell command: POSIX `sh`, always.

    Linux-only is a stated platform model (README), so there is no PowerShell
    branch to keep in step with this one.
    """
    return ["sh", "-c", command]


def _persistent_command(command: str, cwd: Path, state_dir: Path) -> str:
    """`command` with the saved cwd/env restored first and re-saved after.

    State is two files in the server's own directory, so the shell is still a
    fresh process per call: nothing is left running between calls, and a
    cancelled call leaves no session behind.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    cwd_file = _quote(state_dir / "cwd")
    env_file = _quote(state_dir / "env")
    restore = (
        f'if [ -d "$(cat {cwd_file} 2>/dev/null)" ]; then '
        f'cd "$(cat {cwd_file})"; fi\n'
        f"[ -f {env_file} ] && . {env_file} 2>/dev/null\n"
    )
    # The state files hold the exported environment, which carries the
    # secrets the shell inherited, so they are written with a umask that
    # leaves nobody but the owner able to read them (review R16).
    save = (
        "__cgu_rc=$?\n"
        f"( umask 077; pwd > {cwd_file} 2>/dev/null )\n"
        f"( umask 077; export -p > {env_file} 2>/dev/null )\n"
    )
    return f"{restore}{command}\n{save}exit $__cgu_rc\n"


def _quote(path: Path) -> str:
    return "'" + str(path).replace("'", "'\\''") + "'"


def _collect(
    proc: subprocess.Popen[Any],
    *,
    timeout: int,
    cancelled: threading.Event | None,
) -> ShellResult:
    """Wait for `proc` through the SHARED wait loop, and map it to the shell result.

    This function used to be a second implementation of
    `adapters/process/output.py`: its own drain, its own cap, its own copy of
    `kill_tree` — and, fatally, an unbounded `out.join()`. A grandchild that
    inherited the pipe kept it open after the shell exited, so the join waited
    for an EOF that never came and `bash` hung for ever with the deadline
    already passed (review P1.2). The child is still started here, because the
    shell owns its argv and its filtered environment, but the waiting is not
    shell-specific: `wait_bounded` bounds the drain, kills the tree and closes
    the read ends, exactly as it does for git and ripgrep.
    """
    waited = wait_bounded(
        proc, timeout=_deadline(timeout), cancelled=cancelled, cap=BASH_OUTPUT_CAP, poll=_POLL
    )
    return ShellResult(
        stdout=waited.stdout,
        stderr=waited.stderr,
        exit_code=waited.returncode,
        timed_out=waited.end is End.timed_out,
        cancelled=waited.end is End.cancelled,
        # `pipe_held` is a PARTIAL result too: the shell exited, but a
        # descendant kept stdout open, so what was captured is only what
        # arrived before the grace ran out. Reporting it without saying so
        # reads as the command's complete answer (review R7).
        # `truncated` means ONE thing: the byte cap was hit. A held pipe ends
        # the read for a different reason and has its own field, so folding the
        # two together would leave a caller unable to tell "the output was cut
        # at 1 MB" from "a descendant outlived the shell". `render` reports
        # both, each in its own words.
        truncated=waited.end is End.capped,
        pipe_held=waited.end is End.pipe_held,
        timeout=timeout or 0,
    )


def _deadline(timeout: int) -> float | None:
    """This consumer's budget, in the library's words.

    A zero budget is a REAL value here: `--bash-timeout 0` means "unlimited"
    (the CLI says so, and the MCP banner prints "no timeout" for it), and
    today it reaches the wait loop as a zero, which reads as "no deadline".
    The shared library refuses a non-positive deadline, so the translation
    happens HERE, at the consumer's boundary: a legacy unlimited budget is
    `None` there, and "no deadline" is not an error.

    The old behaviour is kept exactly: a zero or a negative budget was, and
    stays, no deadline.
    """
    return float(timeout) if timeout > 0 else None
