"""The transport of the Anthropic-compatible endpoint.

Everything here is HTTP and nothing else: the socket's body limit and the
deadline on the body, the bearer check, the disconnect of a caller that went
away, and the error bodies of the endpoint. What a request *means* and what an
answer *looks like* is `anthropic.py`; the routes and the assembly of the
Litestar application are `app.py`.

The split is deliberately small — four modules for the endpoint, no middleware
framework, no class per function. The transport is a handful of functions that
read a request and answer it.
"""

from __future__ import annotations

import hmac
from typing import Any

import anyio
from litestar import Request, Response

from . import anthropic

__all__ = [
    "BODY_READ_TIMEOUT",
    "MAX_BODY_BYTES",
    "BodyTimeout",
    "BodyTooLarge",
    "authorised",
    "bad_request",
    "body_timeout",
    "denied",
    "read_body",
    "wait_for_disconnect",
]

#: How big a request body the endpoint accepts. A body above it is refused
#: instead of buffered: one client must not be able to exhaust the process.
MAX_BODY_BYTES = 1_000_000

#: How long the whole body may take to arrive, in seconds.
#:
#: The size limit bounds what ONE body costs; it says nothing about how long a
#: client may take to send it. A client that opens a connection and dribbles
#: its body out forever holds its slot for just as long — and the slots are
#: few, so a few such clients keep every other caller out of the endpoint
#: without any of them ever reaching the browser.
#:
#: So the body has a deadline of its own. It is generous on purpose: the
#: limit is here for a client that never finishes, not for a slow link.
BODY_READ_TIMEOUT = 30.0

#: The ASGI event that says the caller is gone.
_DISCONNECT = "http.disconnect"


def authorised(request: Request, token: str) -> bool:
    """Is the caller allowed in?

    The same convention the `mcp` command uses: a shared secret as an
    `Authorization: Bearer <token>`. Compared with `compare_digest`, so a
    wrong token cannot be narrowed down by timing.

    An Anthropic client sends `ANTHROPIC_AUTH_TOKEN` the same way, so pointing
    Claude Code at a protected endpoint needs no extra flag on its side.
    """
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(value.strip().encode("utf-8"), token.encode("utf-8"))


class BodyTooLarge(Exception):
    """The request body is bigger than the endpoint accepts."""


class BodyTimeout(Exception):
    """The request body did not arrive in time."""


async def read_body(request: Request) -> bytes:
    """The body of the request, read up to `MAX_BODY_BYTES` and no further.

    Litestar can hand over the parsed body, but only after buffering whatever
    arrived. The contract refuses a bigger body instead of keeping it, so the
    limit is applied to the stream as it comes in: one client cannot exhaust
    the process with a body it never finishes sending.

    The read also has a DEADLINE, for the same reason in the other
    dimension: a client that keeps a body open without finishing it would
    hold its slot for as long as it likes, and the slots are few. The
    deadline is the whole read, not the gap between two chunks — a client
    that dribbles one byte at a time is bounded by it too.
    """
    chunks: list[bytes] = []
    size = 0
    try:
        with anyio.fail_after(BODY_READ_TIMEOUT):
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_BODY_BYTES:
                    raise BodyTooLarge
                chunks.append(chunk)
    except TimeoutError:
        raise BodyTimeout from None
    return b"".join(chunks)


def denied(request: Request, token: str) -> Response[dict[str, Any]] | None:
    """The 401 for a caller that may not come in, or `None` when it may.

    One gate for every route: a protected endpoint where only part of the
    surface checks the secret is a protected endpoint with a hole in it.
    """
    if not token or authorised(request, token):
        return None
    return Response(
        anthropic.error_body("missing or invalid bearer token", "authentication_error"),
        status_code=401,
        headers={"www-authenticate": "Bearer"},
    )


def bad_request(message: str) -> Response[dict[str, Any]]:
    """The contract's 400: the error envelope, `invalid_request_error`."""
    return Response(
        anthropic.error_body(f"Failed to parse request body: {message}", "invalid_request_error"),
        status_code=400,
    )


def body_timeout() -> Response[dict[str, Any]]:
    """The 408: the body did not arrive in time.

    The same error envelope as every other refusal — the caller reads it the
    same way — but a status that says what happened: the request was not
    wrong, it was late. The turn never starts, so nothing is spent on it.
    """
    return Response(
        anthropic.error_body(
            f"the request body was not received within {BODY_READ_TIMEOUT:.0f}s, "
            "so the request was refused before the turn started",
            "invalid_request_error",
        ),
        status_code=408,
    )


async def wait_for_disconnect(request: Request) -> None:
    """Wait until the caller goes away.

    The endpoint runs one ChatGPT turn per request, and a turn spends the
    shared surface for minutes. A caller that hangs up in the meantime must
    not leave the turn running: it would keep the browser busy for a reply
    nobody will read, and the next request would queue behind it.

    So the caller is watched here, and the watcher cancels the turn.
    """
    while True:
        message = await request.receive()
        if message["type"] == _DISCONNECT:
            return
