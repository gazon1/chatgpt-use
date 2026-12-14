"""`serve` — the Anthropic-compatible endpoint, on Litestar (issue #19).

The use case owns what the endpoint answers; the framework and the socket come
in through `ServePorts`, because the application layer never imports an
adapter. The composition root supplies the Litestar application and the server
that runs it.

The concurrency rule is the whole reason the command lives here and not in the
adapter: **one ChatGPT turn at a time, globally.** A `serve` process is a
client of the same browser surface as `ask`, so its turns go through the same
channel and the same cross-process lock. A second request while a turn runs
queues for the lock instead of interleaving two prompts into one chat.

What the endpoint serves is a *supported subset* of the Anthropic API; the
contract says which one — `docs/contract/contract.json` → `serve.endpoint` —
and the startup banner says the same thing to the user.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from ..domain.errors import AppError, ErrorKind, RequestStatus
from ..domain.models import CommandOutcome, ErrorInfo
from .requests import ChannelOptions, ServeRequest

__all__ = ["LOOPBACK_HOSTS", "Answers", "ServePorts", "is_loopback", "run"]

#: What the endpoint is, in one line — printed when it starts, because a user
#: pointing a client at it needs to know what they are getting.
BANNER = (
    "chatgpt-use serve: an Anthropic-compatible endpoint over your ChatGPT "
    "subscription — the supported subset only (see README, Mode 3)"
)

#: The hosts that are only reachable from this machine. Anything else is on a
#: network, and everything that can reach the port can spend the account.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "0:0:0:0:0:0:0:1"})


def is_loopback(host: str) -> bool:
    """Is `host` only reachable from this machine?"""
    return host.strip().lower() in LOOPBACK_HOSTS


class Answers(Protocol):
    """What the endpoint needs of a channel: one prompt in, one reply out."""

    async def send(self, message: str) -> str:
        """Send `message` and return the reply."""
        ...

    async def close(self) -> None:
        """Close the tab this server opened, when it is allowed to.

        The long-lived case (issue #99): the tab is kept while the server
        serves and closed when it stops, never between two requests.
        """
        ...


class ServePorts(Protocol):
    """What a `serve` is handed: a channel factory, and the server."""

    def channel(self, options: ChannelOptions) -> Answers:
        """The channel the endpoint answers through."""
        ...

    async def run_server(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
        token: str = "",
    ) -> None:
        """Serve the endpoint on `host:port` until the process is stopped.

        Async because the command already runs inside an event loop: a server
        driven by `asyncio.run` or `uvicorn.run` would start a second one, and
        a loop cannot be started inside another.
        """
        ...


async def run(request: ServeRequest, ports: ServePorts) -> CommandOutcome:
    """Serve the endpoint until the process is stopped.

    A server that cannot start is a typed failure, not a traceback: the caller
    is a tool, and it wants the same envelope every other command produces.

    The channel is built once. The lock is taken per turn inside it, so a
    running server does not hold the browser between messages — it holds it
    while a turn runs, which is the rule.
    """
    say: Callable[[str], None] = print
    token = request.token or ""
    if not is_loopback(request.host) and not token:
        # The endpoint has no other gate: exposing it unauthenticated means
        # anyone who can reach the port can spend this account and read the
        # replies. Refusing is the only safe answer to "give me that on a
        # network without a secret".
        return CommandOutcome(
            status=RequestStatus.failed,
            error=ErrorInfo(
                kind=ErrorKind.error,
                message=(
                    f"refusing to serve on {request.host}:{request.port} without a token — "
                    "anything that reaches the port could spend your ChatGPT account. "
                    "Pass --token <secret>, or bind 127.0.0.1 for local use."
                ),
                submitted=None,
            ),
        )
    try:
        # Building the channel is the first thing that can fail — no
        # `chrome-use`, a lock it cannot take, a profile it cannot find — and
        # its message is the one the caller needs.
        channel = ports.channel(request.channel)
        say(f"{BANNER}\nserving on http://{request.host}:{request.port}")
        try:
            await ports.run_server(
                host=request.host,
                port=request.port,
                endpoint=channel.send,
                say=say,
                token=token,
            )
        finally:
            # Orderly shutdown: the tab goes away with the server, and only
            # then (issue #99).
            await channel.close()
    except AppError as exc:
        return CommandOutcome(
            status=exc.status,
            error=ErrorInfo(kind=exc.kind, message=exc.message, submitted=exc.submitted),
        )
    except OSError as exc:
        # A taken port, a host this user may not bind: the socket's own message
        # is the useful one, so it is carried through.
        return CommandOutcome(
            status=RequestStatus.failed,
            error=ErrorInfo(
                kind=ErrorKind.error,
                message=f"could not serve on {request.host}:{request.port}: {exc}",
                submitted=None,
            ),
        )
    return CommandOutcome(
        status=RequestStatus.completed,
        text=f"the endpoint stopped (it was serving {request.host}:{request.port})",
    )
