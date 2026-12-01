"""The composition root: the one place where the concrete parts are wired.

The CLI is handed a runtime; it never builds a browser, a filesystem or a
server itself. There is no container and no service locator — the wiring is
plain constructor arguments.

Only the dependencies a command actually reaches are wired here. The paths
and the other infrastructure services arrive with the port that uses them
(the receipts and the auth store), not before.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .application.requests import CommandRequest
from .application.use_cases import Ports, execute
from .domain.models import CommandOutcome
from .infrastructure.upgrade import SystemUpgrade

__all__ = ["Runtime", "build_runtime"]


@dataclass(frozen=True, slots=True)
class Runtime:
    """Everything a command handler is allowed to reach."""

    execute: Callable[[CommandRequest], CommandOutcome]


def build_runtime() -> Runtime:
    return Runtime(execute=lambda request: execute(request, Ports(upgrade=SystemUpgrade())))
