"""process-kit: the synchronous process primitives two consumers share.

The package is deliberately small and deliberately neutral: it knows how to
start a child, how to supervise it and how to say how it ended, and it knows
NOTHING about shells, permissions, browsers, sandboxes or the applications
that use it.

The public API is these things:

- `CommandSpec` - what to run (argv, cwd, environment, passed descriptors);
- `ProcessPolicy` - how to supervise it (deadline, streams, byte caps, the
  termination strategy);
- `run` - the one entry point that starts the child and owns its lifecycle;
- `RawResult` - what the run produced, in bytes, with one typed outcome;
- `stop_left_running` - how a caller ends a child that refused the signal
  and was handed back;
- `left_running_of` - how a caller gets the child a failed run could not stop.
- `capabilities` - what the platform backend does on this host, and what it
  cannot do.
- `UnsupportedHost` - the host is in a mode the library cannot support, and
  a run is refused in it rather than made on a guess.
"""

from __future__ import annotations

from .backend import Capabilities, UnsupportedHost, capabilities
from .command import CommandSpec
from .result import (
    Cancelled,
    Capped,
    CaptureFailed,
    Exited,
    IncompleteCapture,
    LeftRunning,
    Outcome,
    RawResult,
    SpawnFailed,
    SpawnFailureKind,
    TimedOut,
)
from .runner import left_running_of, run, stop_left_running
from .supervision import (
    Cancellation,
    DirectChildOnly,
    OwnedProcessGroup,
    ProcessPolicy,
    StreamMode,
)

__all__ = [
    "Cancellation",
    "Cancelled",
    "Capabilities",
    "Capped",
    "CaptureFailed",
    "CommandSpec",
    "DirectChildOnly",
    "Exited",
    "IncompleteCapture",
    "LeftRunning",
    "Outcome",
    "OwnedProcessGroup",
    "ProcessPolicy",
    "RawResult",
    "SpawnFailed",
    "SpawnFailureKind",
    "StreamMode",
    "TimedOut",
    "UnsupportedHost",
    "capabilities",
    "left_running_of",
    "run",
    "stop_left_running",
]
