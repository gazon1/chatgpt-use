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

import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...domain.enums import PermissionMode
from ..process.output import drain, kill_tree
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
    #: The deadline that stopped it, for the message.
    timeout: int = 0

    def render(self) -> str:
        note = None
        if self.cancelled:
            note = "[cancelled — the command was stopped]"
        elif self.timed_out:
            note = f"[timed out after {self.timeout}s — the command was killed; output is partial]"
        out = ""
        if note:
            out += note + "\n"
        if self.stdout:
            out += self.stdout
        if self.stderr:
            if out and not out.endswith("\n"):
                out += "\n"
            out += "[stderr]\n" + self.stderr
        if self.truncated:
            out += f"\n[output truncated at {BASH_OUTPUT_CAP} characters]"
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
    if os.name != "nt":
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
    if os.name != "nt":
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
    if os.name == "nt":
        return [
            "powershell.exe",
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            command,
        ]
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
    save = f"__cgu_rc=$?\npwd > {cwd_file} 2>/dev/null\nexport -p > {env_file} 2>/dev/null\n"
    return f"{restore}{command}\n{save}exit $__cgu_rc\n"


def _quote(path: Path) -> str:
    return "'" + str(path).replace("'", "'\\''") + "'"


def _collect(
    proc: subprocess.Popen[Any],
    *,
    timeout: int,
    cancelled: threading.Event | None,
) -> ShellResult:
    """Wait for `proc`, killing its group on a deadline or a cancel.

    The draining, the cap, the process-group kill and the wait were a second
    implementation of `adapters/process/output.py` — different timeout rules,
    a different cap constant and its own copy of `kill_tree`. Review R2-11
    named that: one mechanism, not three. The child is already started here
    (the shell needs `start_new_session` for its own reasons), so this waits on
    it with the same pieces the runner uses rather than re-deriving them.
    """
    out = drain(proc.stdout, BASH_OUTPUT_CAP)
    err = drain(proc.stderr, BASH_OUTPUT_CAP)
    out.start()
    err.start()
    deadline = None if timeout is None or timeout <= 0 else time.monotonic() + timeout
    timed_out = False
    was_cancelled = False
    while True:
        code = proc.poll()
        if code is not None:
            break
        if cancelled is not None and cancelled.is_set():
            was_cancelled = True
            kill_tree(proc)
            code = proc.wait()
            break
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            kill_tree(proc)
            code = proc.wait()
            break
        time.sleep(_POLL)
    out.join()
    err.join()
    return ShellResult(
        stdout=out.text(),
        stderr=err.text(),
        exit_code=code,
        timed_out=timed_out,
        cancelled=was_cancelled,
        truncated=out.truncated or err.truncated,
        timeout=timeout or 0,
    )
