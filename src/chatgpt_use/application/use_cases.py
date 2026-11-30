"""The application use cases: one typed request in, one command outcome out.

The CLI never owns a browser, a filesystem or a server: it builds a request and
calls `execute`. The ported behaviour lands here, one command at a time, in the
issues the migration plan names.
"""

from __future__ import annotations

from ..domain.models import CommandOutcome
from .requests import CommandRequest

__all__ = ["PendingPortError", "execute"]


class PendingPortError(RuntimeError):
    """The command's behaviour has not been ported to Python yet."""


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


def execute(request: CommandRequest) -> CommandOutcome:
    """Run one command request."""
    issue = _OWNER_ISSUES.get(request.command)
    raise PendingPortError(
        f"{request.command} is not ported to Python yet" + (f" (issue #{issue})" if issue else "")
    )
