"""The composition root: the one place where the concrete parts are wired.

The CLI is handed a runtime; it never builds a browser, a filesystem or a
server itself. There is no container and no service locator — the wiring is
plain constructor arguments.

Only the dependencies a command actually reaches are wired here. The paths
and the other infrastructure services arrive with the port that uses them
(the receipts and the auth store), not before.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from collections.abc import Callable

from .adapters.browser.chrome_use import find_binary
from .adapters.browser.session import BrowserOpener
from .adapters.http.app import create_app
from .application.channel import Channel
from .application.requests import ChannelOptions, CommandRequest
from .application.use_cases import Ports, execute
from .domain.enums import BusyPolicy
from .domain.errors import AppError, ErrorKind
from .domain.models import CommandOutcome
from .infrastructure.conversations import ConversationStore
from .infrastructure.paths import Paths
from .infrastructure.receipts import ReceiptStore
from .infrastructure.surface_lock import SurfaceLock
from .infrastructure.throttle import Throttle
from .infrastructure.upgrade import SystemUpgrade

__all__ = ["Runtime", "build_channel", "build_runtime"]

#: What the user is told when there is no `chrome-use` to drive.
MISSING_BINARY = (
    "`chrome-use` is not installed — install it (no npm, no token):\n"
    "  curl -fsSL https://raw.githubusercontent.com/leeguooooo/chrome-use/main/install.sh | sh"
)


@dataclass(frozen=True, slots=True)
class Runtime:
    """Everything a command handler is allowed to reach."""

    execute: Callable[[CommandRequest], Awaitable[CommandOutcome]]


def build_channel(
    options: ChannelOptions,
    *,
    conversation_id: str | None = None,
    on_latch: Callable[[str], None] | None = None,
) -> Channel:
    """The channel a command drives the ChatGPT window through.

    The lock is the Rust reference's: the same file, the same primitive, so
    the two implementations exclude each other during the transition. The wait
    limit is the command's own timeout — a run that waits longer than it
    would have taken to do the work is not worth queueing for.
    """
    binary = find_binary()
    if binary is None:
        raise AppError(ErrorKind.error, MISSING_BINARY)
    paths = Paths.from_environment()
    lock = SurfaceLock(
        paths.surface_lock,
        busy_fail=options.busy is BusyPolicy.fail,
        wait_limit=float(max(options.timeout, 1)),
    )
    opener = BrowserOpener(
        binary=binary,
        session=options.session or "",
        profile=options.profile,
        project=options.project,
        timeout=float(options.timeout),
        conversation_id=conversation_id,
        on_latch=on_latch,
    )
    return Channel(
        surface=lock,
        opener=opener,
        timeout=float(options.timeout),
        pacing=Throttle(paths.throttle_file, paths.ledger_file),
    )


class _ServePorts:
    """The `serve` command's ports: this root's channels, and the HTTP server."""

    def __init__(self) -> None:
        self._http = _HttpServer()

    def channel(self, options: ChannelOptions) -> Channel:
        """The channel every command uses, so `serve` shares the one lock."""
        return build_channel(options)

    async def run_server(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
        token: str = "",
    ) -> None:
        await self._http.serve(host=host, port=port, endpoint=endpoint, say=say, token=token)


#: How many HTTP requests may be in flight at once. The turn itself is
#: serialised by the channel's lock, so this is the queue in front of it: a few
#: callers waiting is ordinary, a hundred is a runaway client.
MAX_CONCURRENT_REQUESTS = 8


class _HttpServer:
    """The Litestar application, served by uvicorn until the process stops.

    Litestar owns the application and the routing; uvicorn is the ASGI server
    that gives it a socket. Both live here because this is the one layer that
    may know which framework is in use.
    """

    async def serve(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
        token: str = "",
    ) -> None:
        import uvicorn

        say(f"anthropic-compatible endpoint ready on http://{host}:{port}")
        if token:
            say("bearer token required; send it as `Authorization: Bearer <token>`")
        # `log_level="warning"`: the endpoint's own stderr is the turn's
        # progress; uvicorn's per-request access log would drown it, and one
        # request per model call is a lot of lines.
        config = uvicorn.Config(
            create_app(endpoint, token=token),
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
            # One ChatGPT turn runs at a time, so a request beyond a small queue
            # can only wait for the ones ahead of it. Without a limit uvicorn
            # keeps accepting and buffering them; with one the excess is
            # refused instead of held in memory — which matters most when the
            # endpoint is bound beyond loopback.
            limit_concurrency=MAX_CONCURRENT_REQUESTS,
        )
        # `Server.serve` is awaited, not `uvicorn.run`: the CLI already owns
        # the event loop (it takes the lifecycle hold inside `asyncio.run`, so
        # a signal stops the child a turn started), and a server cannot start a
        # second one inside it. The server still handles its own SIGTERM.
        await uvicorn.Server(config).serve()


def build_runtime() -> Runtime:
    # The channel factory is handed in rather than imported: the application
    # layer never builds a browser itself, and the composition root is the
    # only place that knows how.
    paths = Paths.from_environment()
    ports = Ports(
        upgrade=SystemUpgrade(),
        serve=_ServePorts(),
        receipts=ReceiptStore(paths),
        say=_diagnostic,
    )
    conversations = ConversationStore(paths)
    return Runtime(
        execute=lambda request: execute(
            request, channel=build_channel, ports=ports, conversations=conversations
        )
    )


def _diagnostic(line: str) -> None:
    """Everything the tool narrates goes to stderr: stdout is the envelope."""
    print(line, file=sys.stderr)
