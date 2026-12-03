"""`subprocess` execution as the application's `ProcessRunner` port.

`handoff` launches `codex exec` or `claude -p`. Doing that from `application`
coupled the workflow to `subprocess`; this adapter is the one place that runs a
child process for it.

It is a THIN configuration of `run_bounded`, not a second runner. The earlier
version waited on the child itself, which gave it a third set of rules: no
output cap, no cancel flag, and a process tree killed by its own copy of
`_terminate_tree`. Every one of those is something `run_bounded` already does,
so this class now owns nothing but the argv, the deadline and the mapping to
`ProcessOutcome`.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from pathlib import Path

from ...application.ports import ProcessOutcome
from .output import DEFAULT_CAP, run_bounded

__all__ = ["SubprocessRunner"]


class SubprocessRunner:
    """Run an explicit argv to completion, under a deadline, with bounded output.

    `default_timeout` is not optional by accident: a child with no deadline is
    a command that can hold the process forever, and the composition root sets
    a real one. `None` here means "the caller must pass one".
    """

    def __init__(
        self,
        *,
        default_timeout: float | None = None,
        cap: int = DEFAULT_CAP,
        cancelled: threading.Event | None = None,
    ) -> None:
        self.default_timeout = default_timeout
        self.cap = cap
        self.cancelled = cancelled

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float | None = None,
    ) -> ProcessOutcome:
        budget = self.default_timeout if timeout is None else timeout
        try:
            result = run_bounded(
                list(argv),
                cwd=str(cwd),
                timeout=budget,
                cancelled=self.cancelled,
                cap=self.cap,
                # The executor's report is one interleaved log; splitting it
                # would reorder a build's progress against its warnings.
                merge_stderr=True,
            )
        except FileNotFoundError:
            return ProcessOutcome(returncode=-1, missing=True)
        return ProcessOutcome(returncode=result.returncode)
