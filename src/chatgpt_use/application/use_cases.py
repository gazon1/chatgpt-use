"""The application use cases: one typed request in, one command outcome out.

The CLI never owns a browser, a filesystem or a server: it builds a request and
calls `execute`. The ported behaviour lands here, one command at a time, in the
issues the migration plan names.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..domain.models import CommandOutcome
from .requests import CommandRequest, UpgradeRequest
from .upgrade import UpgradePorts
from .upgrade import run as run_upgrade

__all__ = ["PendingPortError", "Ports", "execute"]


class PendingPortError(RuntimeError):
    """The command's behaviour has not been ported to Python yet."""


@dataclass(frozen=True, slots=True)
class Ports:
    """The outside world the use cases may reach.

    The composition root fills it with the real adapters; a use case never
    imports the infrastructure itself.
    """

    upgrade: UpgradePorts


#: The issue that owns each command's behaviour (docs/migration-plan.md).
_OWNER_ISSUES = {
    "ask": 16,
    "run": 17,
    "review": 17,
    "work": 17,
    "handoff": 17,
    "refresh": 15,
    "serve": 19,
    "mcp": 18,
    "agent-mcp": 18,
    "init": 18,
    "status": 16,
    "resume": 16,
    "cancel": 16,
    "upgrade": 7,
}


def execute(request: CommandRequest, ports: Ports) -> CommandOutcome:
    """Run one command request."""
    if isinstance(request, UpgradeRequest):
        return run_upgrade(request, ports.upgrade)
    issue = _OWNER_ISSUES.get(request.command)
    raise PendingPortError(
        f"{request.command} is not ported to Python yet" + (f" (issue #{issue})" if issue else "")
    )
