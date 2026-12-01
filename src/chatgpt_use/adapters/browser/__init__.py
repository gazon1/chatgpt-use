"""The browser adapter: the `chrome-use` subprocess and the surface around it.

Today it holds the process lifecycle (issue #2): one deadline, one cleanup
path, one place where a child is stopped. The DOM probes and the turn state
machine land here with #15 and #16.
"""

from .process import (
    ProcessCancelled,
    ProcessError,
    ProcessFailed,
    ProcessResult,
    ProcessSpawnError,
    ProcessTimeout,
    ProcessWaitError,
    run_process,
)

__all__ = [
    "ProcessCancelled",
    "ProcessError",
    "ProcessFailed",
    "ProcessResult",
    "ProcessSpawnError",
    "ProcessTimeout",
    "ProcessWaitError",
    "run_process",
]
