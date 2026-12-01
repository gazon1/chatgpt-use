"""The application use cases: one typed request in, one command outcome out.

The CLI never owns a browser, a filesystem or a server: it builds a request and
calls `execute`. The ported behaviour lands here, one command at a time, in the
issues the migration plan names.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace

from ..domain.defaults import CONNECTORS_SETTINGS_URL
from ..domain.errors import AppError, ErrorKind, RequestStatus
from ..domain.models import CommandOutcome, ErrorInfo
from ..domain.turn import RefreshOutcome
from .channel import Channel
from .requests import ChannelOptions, CommandRequest, RefreshRequest

__all__ = ["ChannelFactory", "PendingPortError", "execute"]


class PendingPortError(RuntimeError):
    """The command's behaviour has not been ported to Python yet."""


#: What builds the channel a command drives. The application layer asks for
#: one; the composition root is what knows how to build it.
ChannelFactory = Callable[[ChannelOptions], Channel]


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


def execute(request: CommandRequest, *, channel: ChannelFactory) -> CommandOutcome:
    """Run one command request."""
    if isinstance(request, RefreshRequest):
        return asyncio.run(_refresh(request, channel))
    issue = _OWNER_ISSUES.get(request.command)
    raise PendingPortError(
        f"{request.command} is not ported to Python yet" + (f" (issue #{issue})" if issue else "")
    )


async def _refresh(request: RefreshRequest, factory: ChannelFactory) -> CommandOutcome:
    """Re-sync a connector in the ChatGPT settings page.

    No chat, no project, no model picker — just a logged-in page to drive.
    The timeout floor is the Rust reference's: a refresh that runs out of
    time is not a refresh that never happened.
    """
    options = replace(request.channel, project="", timeout=max(request.channel.timeout, 60))
    url = request.url or CONNECTORS_SETTINGS_URL
    try:
        outcome = await factory(options).refresh(request.connector, url)
    except AppError as exc:
        return _failure(exc)
    if not outcome.ok:
        return _failure(AppError(ErrorKind.error, _refresh_failed(request.connector, outcome)))
    return CommandOutcome(
        status=RequestStatus.completed,
        text=(
            f"opened {outcome.connector!r}, clicked {outcome.refresh!r}\n"
            "refresh: done — ChatGPT re-ran tools/list against the server."
        ),
    )


def _failure(exc: AppError) -> CommandOutcome:
    """A failure, as the envelope reports it."""
    return CommandOutcome(
        status=exc.status,
        error=ErrorInfo(kind=exc.kind, message=exc.message, submitted=exc.submitted),
    )


def _refresh_failed(connector: str, outcome: RefreshOutcome) -> str:
    """What a missed refresh says — and how to finish it by hand."""
    seen = " | ".join(outcome.controls) if outcome.controls else "(none)"
    return (
        f"refresh failed at step '{outcome.step}' for connector {connector!r}.\n"
        f"Finish manually: ChatGPT → Settings → Apps → {connector} → Refresh.\n"
        f"Controls I saw: {seen}"
    )
