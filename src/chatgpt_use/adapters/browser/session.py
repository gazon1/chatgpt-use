"""The browser session: a live ChatGPT window, as the application sees it.

The application layer talks to a *session*: something with a turn to run and
a refresh to do. This module is the browser's answer to that — it holds the
connected window and hands out the two things the application may ask of it.

Nothing here decides anything: the turn state machine (`turn.py`) decides
what a turn does, and the conversation (`conversation.py`) decides which chat
the turn is in. This is the wiring between them.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ...domain.enums import CleanupScope
from ...domain.turn import CloseOutcome, RefreshOutcome, SendOptions
from ...infrastructure.projects import ProjectState
from .conversation import Connected, connect
from .turn import POLL_INTERVAL, TurnRunner

__all__ = ["BrowserOpener", "BrowserSession"]


class BrowserSession:
    """A connected ChatGPT window: a turn to run, and a refresh to do."""

    def __init__(
        self,
        connected: Connected,
        *,
        options: SendOptions | None = None,
        progress: Callable[[str], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        poll_interval: float = POLL_INTERVAL,
        connector: str | None = None,
    ) -> None:
        self.connected = connected
        self.turn = TurnRunner(
            connected.page,
            connected.conversation,
            options=options,
            progress=progress,
            cancelled=cancelled,
            poll_interval=poll_interval,
            connector=connector,
        )

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        """Wait for a conversation's reply in the server record, typing nothing."""
        self.connected.conversation.latch(conversation_id)
        return await self.turn.await_record(budget)

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        """Press stop on one pinned conversation, and nothing else."""
        self.connected.conversation.latch(conversation_id)
        await self.turn.cancel_pinned(budget)

    async def close(self, *, timeout: float) -> CloseOutcome:
        """Close the tabs this session owns, and say what was proved.

        The one lifecycle operation of a session (#99): the browser tab
        goes away when the work is done, and the answer says whether it
        really did.
        """
        return await self.connected.page.close(timeout)

    async def refresh(self, connector: str, url: str, *, timeout: float) -> RefreshOutcome:
        """Open the connector's settings page and click its Refresh button."""
        return await self.connected.page.refresh(connector, url, timeout=timeout)

    async def set_title(self, title: str, *, timeout: float) -> bool:
        """Set the visible title of the chat this tab is showing, and verify it.

        The title is renamed through the page's own controls and read back:
        a rename that cannot be seen is a failure the caller has to report.
        """
        return await self.connected.page.set_title(
            title, timeout, self.connected.conversation.convo_id or ""
        )


class BrowserOpener:
    """What opens the browser session."""

    def __init__(
        self,
        *,
        binary: Path | str,
        session: str,
        profile: str,
        project: str = "",
        timeout: float = 300.0,
        options: SendOptions | None = None,
        progress: Callable[[str], None] | None = None,
        cancelled: Callable[[], bool] | None = None,
        poll_interval: float = POLL_INTERVAL,
        connector: str | None = None,
        conversation_id: str | None = None,
        on_latch: Callable[[str], None] | None = None,
        projects: ProjectState | None = None,
        exclusive: bool = False,
        cleanup: CleanupScope = CleanupScope.off,
        diagnostic: Callable[[str], None] | None = None,
    ) -> None:
        self.binary = binary
        self.session = session
        self.profile = profile
        self.project = project
        self.timeout = timeout
        self.options = options
        self.progress = progress
        self.cancelled = cancelled
        self.poll_interval = poll_interval
        #: A ChatGPT app to @-mention into every message (see `work`).
        self.connector = connector
        #: A conversation to pin from the first turn (named conversations).
        self.conversation_id = conversation_id
        self.on_latch = on_latch
        #: What the project flow remembers about a creation it could not
        #: confirm. The note has to outlive the run that left it.
        self.projects = projects
        #: Is the session this run's own? A session of the run's own may be
        #: swept, and a tab that appears in it is this run's; a session
        #: another consumer may be using is neither (issue #101).
        self.exclusive = exclusive
        #: The policy: when the tab may be closed, an open that failed still
        #: closes the tab it created.
        self.cleanup = cleanup
        #: Where a diagnostic about that cleanup goes: stderr, never the
        #: envelope.
        self.diagnostic = diagnostic

    async def open(self) -> BrowserSession:
        """Open ChatGPT and return the session."""
        connected = await connect(
            binary=self.binary,
            session=self.session,
            profile=self.profile,
            timeout=self.timeout,
            project=self.project,
            progress=self.progress,
            cancelled=self.cancelled,
            conversation_id=self.conversation_id,
            on_latch=self.on_latch,
            projects=self.projects,
            exclusive=self.exclusive,
            cleanup=self.cleanup,
            diagnostic=self.diagnostic,
        )
        return BrowserSession(
            connected,
            options=self.options,
            progress=self.progress,
            cancelled=self.cancelled,
            poll_interval=self.poll_interval,
            connector=self.connector,
        )
