"""The shell tools: one-shot and persistent.

Both paths delegate process supervision to the shared ``process-kit`` package.
chatgpt-use keeps its own policy here: permissions, environment filtering,
persistent shell state and ownership of any process that could not be stopped.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

from process_kit import (
    Cancelled,
    Capped,
    CaptureFailed,
    CommandSpec,
    IncompleteCapture,
    LeftRunning,
    OwnedProcessGroup,
    ProcessPolicy,
    RawResult,
    SpawnFailed,
    StreamMode,
    TimedOut,
    left_running_of,
    run,
    stop_left_running,
)

from ...domain.enums import PermissionMode
from ..process.output import DRAIN_GRACE
from .policy import filtered_env

__all__ = [
    "BASH_OUTPUT_CAP",
    "DEFAULT_BASH_TIMEOUT",
    "ShellResult",
    "left_running_of",
    "persistent_shell",
    "run_oneshot",
    "stop_left_running",
]

#: How long a shell command may run when the caller names no limit.
DEFAULT_BASH_TIMEOUT = 300
#: How many bytes of the child's stdout *and* stderr are kept, per stream.
BASH_OUTPUT_CAP = 1_000_000


@dataclass(frozen=True, slots=True)
class ShellResult:
    stdout: str
    stderr: str
    exit_code: int | None = None
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    #: The shell exited but a DESCENDANT kept the pipe; the text is a prefix.
    pipe_held: bool = False
    #: The pipe could not be read (a read error, distinct from a cap or a held pipe).
    capture_failed: bool = False
    #: The shell never started at all.
    spawn_failed: bool = False
    #: Why the spawn failed, when it did.
    spawn_error: str = ""
    #: A child that refused to stop and is still owned by the caller.
    left_running: LeftRunning | None = None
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
        elif self.spawn_failed:
            footer = f"\n[bash: FAILED — could not start a shell: {self.spawn_error}]"
        out = ""
        if self.stdout:
            out += self.stdout
        if self.stderr:
            if out and not out.endswith("\n"):
                out += "\n"
            out += "[stderr]\n" + self.stderr
        if self.pipe_held:
            out += (
                "\n[bash: PARTIAL — a descendant of the command held stdout open "
                "after it exited, so the capture stopped early.]"
            )
        elif self.truncated:
            out += f"\n[bash: PARTIAL — output stopped at {BASH_OUTPUT_CAP} bytes.]"
        elif self.capture_failed:
            out += "\n[bash: PARTIAL — the output pipe could not be read.]"
        out += footer
        if self.exit_code is not None and self.exit_code != 0 and not self.cancelled:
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
    return _run_shell(command, cwd=cwd, mode=mode, timeout=timeout, cancelled=cancelled)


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
    script = _persistent_command(command, cwd, state_dir)
    return _run_shell(script, cwd=cwd, mode=mode, timeout=timeout, cancelled=cancelled)


def _run_shell(
    script: str,
    *,
    cwd: Path,
    mode: PermissionMode,
    timeout: int = DEFAULT_BASH_TIMEOUT,
    cancelled: threading.Event | None = None,
) -> ShellResult:
    """One private execution helper shared by one-shot and persistent shells."""
    env = filtered_env(mode)
    spec = CommandSpec("sh", ("-c", script), cwd=cwd, env=env)
    policy = ProcessPolicy(
        strategy=OwnedProcessGroup(drain_grace=DRAIN_GRACE),
        timeout=_deadline(timeout),
        streams=StreamMode.CAPTURED,
        stdout_cap=BASH_OUTPUT_CAP,
        stderr_cap=BASH_OUTPUT_CAP,
    )
    raw: RawResult = run(spec, policy, cancelled=cancelled, inherit_stdin=True)
    outcome = raw.outcome
    spawn_failed = isinstance(outcome, SpawnFailed)
    spawn_error = outcome.message if spawn_failed else ""
    return ShellResult(
        stdout=raw.stdout.decode("utf-8", errors="replace"),
        stderr=raw.stderr.decode("utf-8", errors="replace"),
        exit_code=raw.returncode,
        timed_out=isinstance(outcome, TimedOut),
        cancelled=isinstance(outcome, Cancelled),
        truncated=isinstance(outcome, Capped),
        pipe_held=isinstance(outcome, IncompleteCapture),
        capture_failed=isinstance(outcome, CaptureFailed),
        spawn_failed=spawn_failed,
        spawn_error=spawn_error,
        left_running=raw.left_running,
        timeout=timeout or 0,
    )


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


# Re-exported from the shared library for callers that need to stop a
# child a run could not stop.
