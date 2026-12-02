"""`subprocess` execution as the application's `ProcessRunner` port.

`handoff` launches `codex exec` or `claude -p`. Doing that from `application`
coupled the workflow to `subprocess`; this adapter is the one place that runs a
child process for it, and it owns the two things the review asked for:

- **a deadline**, so a hung executor cannot wait forever;
- **the whole process group**, so a timed-out run does not leave grandchildren
  behind (a `codex` that spawned a build, say).

No process framework here: two executors, one small adapter.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
from collections.abc import Sequence
from pathlib import Path

from ...application.ports import ProcessOutcome

__all__ = ["SubprocessRunner"]


class SubprocessRunner:
    """Run an explicit argv to completion, under a deadline."""

    def __init__(self, *, default_timeout: float | None = None) -> None:
        self.default_timeout = default_timeout

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float | None = None,
    ) -> ProcessOutcome:
        budget = self.default_timeout if timeout is None else timeout
        # Its own session, so the whole tree can be signalled as a group.
        new_session = os.name != "nt"
        try:
            proc = subprocess.Popen(  # noqa: S603
                argv,
                cwd=str(cwd),
                start_new_session=new_session,
            )
        except FileNotFoundError:
            return ProcessOutcome(returncode=-1, missing=True)
        try:
            return ProcessOutcome(returncode=proc.wait(timeout=budget))
        except subprocess.TimeoutExpired:
            _terminate_tree(proc)
            return ProcessOutcome(returncode=-1)


def _terminate_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill the child and everything it started, then reap it."""
    if os.name != "nt":
        # `start_new_session` made the child a group leader: its pid is the id
        # of the group holding every descendant.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        subprocess.run(  # noqa: S603
            ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
        )
    proc.kill()
    proc.wait()
