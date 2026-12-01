"""The channel: the one door between a command and the ChatGPT window.

The channel is where the pieces meet, and it is deliberately thin. It owns
exactly two things:

- **the lock.** The shared ChatGPT surface is concurrency-1: one logged-in
  tab and an account that rate-limits hard. The lock is taken before the
  browser is touched and released when the channel closes — never per turn.
- **the classification.** A failure says whether the prompt reached ChatGPT,
  and that answer comes from the turn's own evidence, not from the shape of
  the exception. A turn that failed before the submit is "not submitted" and
  safe to retry; a turn that failed after it is "incomplete".

Everything else — which browser, which profile, which conversation — is
behind the ports below. The concrete parts live in the adapters and are
wired in the composition root, so this module stays free of Chrome, of
`chrome-use` and of the DOM.
"""

from __future__ import annotations

from typing import Protocol

from ..domain.errors import AppError
from ..domain.turn import RefreshOutcome, classify

__all__ = ["Channel", "Session", "SessionOpener", "SurfacePort", "TurnPort"]


class SurfacePort(Protocol):
    """The lock on the shared ChatGPT surface."""

    async def __aenter__(self) -> SurfacePort: ...

    async def __aexit__(self, *_exc: object) -> None: ...


class TurnPort(Protocol):
    """One turn: submit, observe, complete."""

    #: Whether the prompt reached ChatGPT. Set the moment the submit is
    #: accepted; every later failure is "incomplete", never "not sent".
    submitted: bool

    async def run(self, message: str, *, budget: float) -> str:
        """Send `message` and return the reply."""
        ...


class Session(Protocol):
    """A live ChatGPT window: a turn to run, and the refresh side flow."""

    @property
    def turn(self) -> TurnPort: ...

    async def refresh(self, connector: str, url: str, *, timeout: float) -> RefreshOutcome:
        """Re-sync a connector in the ChatGPT settings page."""
        ...


class SessionOpener(Protocol):
    """What opens a session."""

    async def open(self) -> Session:
        """Open ChatGPT and return the session."""
        ...


class Channel:
    """The ChatGPT surface, as the commands see it."""

    def __init__(
        self,
        *,
        surface: SurfacePort,
        opener: SessionOpener,
        timeout: float,
    ) -> None:
        self.surface = surface
        self.opener = opener
        self.timeout = timeout

    async def send(self, message: str) -> str:
        """Send one message and return ChatGPT's completed reply.

        The lock is held for the whole turn — the connection included, since
        opening the shared tab is itself destructive to whatever else is in it.
        """
        async with self.surface:
            session = await self.opener.open()
            try:
                return await session.turn.run(message, budget=self.timeout)
            except AppError as exc:
                raise classify(exc, session.turn.submitted) from None
            except Exception as exc:
                raise classify(exc, session.turn.submitted) from None

    async def refresh(self, connector: str, url: str) -> RefreshOutcome:
        """Re-sync a connector in the ChatGPT settings page.

        The tab is deliberately left open: closing it costs about 45 backend
        requests per run and trips the account's throttle.
        """
        async with self.surface:
            session = await self.opener.open()
            return await session.refresh(connector, url, timeout=self.timeout)
