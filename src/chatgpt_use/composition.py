"""The composition root: the one place where the concrete parts are wired.

The CLI is handed a runtime; it never builds a browser, a filesystem or a
server itself. There is no container and no service locator — the wiring is
plain constructor arguments.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .application.requests import CommandRequest
from .application.use_cases import execute
from .domain.models import CommandOutcome
from .infrastructure.paths import Paths

__all__ = ["Runtime", "build_runtime"]


@dataclass(frozen=True, slots=True)
class Runtime:
    """Everything a command handler is allowed to reach."""

    paths: Paths
    execute: Callable[[CommandRequest], CommandOutcome]


def build_runtime() -> Runtime:
    return Runtime(paths=Paths.from_environment(), execute=execute)
