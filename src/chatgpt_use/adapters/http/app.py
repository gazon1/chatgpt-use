"""The Anthropic-compatible endpoint: Litestar owns the HTTP (issue #19).

`docs/contract/contract.json` → `serve` is the arbiter: the routes, the
request shape, the message and the error bodies, and the order of the SSE
events. Litestar owns the server lifecycle, the routing, the request parsing
and the response lifecycle; this module owns only what is specific to the
endpoint — the routes, the translation of a request into one prompt, the one
turn it answers with, and the mapping of an answer back into Anthropic's
shapes.

The endpoint is four small modules, and each owns one thing:

- `app` — the routes and the assembly of the Litestar application;
- `transport` — the HTTP: the body limit and its deadline, the bearer check,
  the disconnect, the error bodies;
- `anthropic` — the request and response mapping;
- `tool_protocol` — the text tool protocol.

The shapes on the wire are deliberately the *supported subset*, not the API:

- `POST /v1/messages` answers with a text block, or with a tool use when the
  reply carries one, and nothing else;
- every request becomes ONE prompt for the ChatGPT channel, so the caller's
  sampling controls are not forwarded — see `UNSUPPORTED` below;
- a channel failure is a 200 with an explanatory text block, so the caller
  sees it in the conversation instead of crashing (the contract's note).

The Rust reference is `src/cmd/serve.rs`. The protocol-level tests in
`tests/python/test_http_protocol.py` drive this app with a real HTTP client.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

import anyio
from litestar import Litestar, Request, Response, get, post
from litestar.response import Stream
from pydantic import ValidationError

from ...domain.errors import AppError, ErrorKind
from . import anthropic, tool_protocol, transport

# The translation lives in `anthropic`; these names are re-exported because they
# are part of the endpoint's identity and are read from here.
from .anthropic import MESSAGE_ID, MODEL_ID, sse_body

# The limits live in `transport` — the body limit and its deadline are HTTP
# facts — and are re-exported because they are part of the endpoint's identity.
from .transport import BODY_READ_TIMEOUT, MAX_BODY_BYTES

__all__ = [
    "BODY_READ_TIMEOUT",
    "MAX_BODY_BYTES",
    "MESSAGE_ID",
    "MODEL_ENTRY",
    "MODEL_ID",
    "STREAMING_NOTE",
    "UNSUPPORTED",
    "WhatAnswers",
    "create_app",
    "sse_body",
]

#: The `/v1/models` entry — the endpoint is the model.
MODEL_ENTRY = {
    "id": "chatgpt-use-web",
    "object": "model",
    "created": 1700000000,
    "owned_by": "chatgpt-use",
}

#: What the endpoint does NOT do, in the request's own vocabulary. The issue
#: asks for this to be explicit rather than silently accepted: every field
#: below is read by the Anthropic API and is meaningless over a browser chat,
#: so a caller that depends on one would otherwise be quietly misled.
UNSUPPORTED: Mapping[str, str] = {
    "max_tokens": (
        "the reply is whatever ChatGPT produces; the endpoint cannot cap it, "
        "and the value is not forwarded"
    ),
    "temperature": "no sampling control exists behind the browser channel",
    "top_p": "no sampling control exists behind the browser channel",
    "top_k": "no sampling control exists behind the browser channel",
    "stop_sequences": "the channel does not stop on a sequence",
    "metadata": "there is no request metadata to carry",
    "thinking": "ChatGPT's reasoning is not exposed through the browser",
    "tool_choice": "the tool choice is ChatGPT's, not the caller's",
}

#: What `stream: true` really is, said plainly. The browser channel returns a
#: COMPLETED reply — the turn's state machine returns `str` only when the
#: reply has settled — so the endpoint cannot emit deltas as ChatGPT writes
#: them. It emits the correct SSE event sequence, all at once, after the
#: reply exists. `contract.json` → `serve.endpoint.sse.note` states the same
#: thing: "the whole reply is computed first, then every event is written at
#: once". A client that needs incremental text does not get it here.
STREAMING_NOTE = (
    "`stream: true` is buffered SSE compatibility, not incremental streaming: "
    "the events are correct and in order, but they all arrive once the reply "
    "has completed, because the browser channel returns a finished reply"
)

#: What answers a request: the prompt, and the answer.
#:
#: The answer is the text of the reply, or the content blocks of an Anthropic
#: message (a tool use among them).
WhatAnswers = Callable[[str], Awaitable[str | Sequence[Mapping[str, Any]]]]


# -- the routes --------------------------------------------------------------
#
# Everything below is the endpoint: the routes, the one turn a request
# answers with, and the response. The transport is `transport.py` and the
# translation is `anthropic.py`, so both can be read and tested without the
# routes in the way.


async def _answer_the_turn(
    request: Request, turn: WhatAnswers, prompt: str
) -> str | Sequence[Mapping[str, Any]]:
    """The turn, with the caller watched: a client that goes away cancels it.

    A turn spends the shared ChatGPT surface for minutes. A caller that hangs
    up in the meantime must not leave it running: the turn would keep the
    browser busy for a reply nobody will read, and the next request would
    queue behind it.

    So the ASGI channel is watched for the disconnect, and the turn is
    cancelled when it comes. The cancellation reaches the channel, whose
    `finally` gives the surface lock back — so the next request may run.
    """
    answer: str | Sequence[Mapping[str, Any]] | None = None
    failure: BaseException | None = None
    disconnected = False

    async with anyio.create_task_group() as group:

        async def run() -> None:
            nonlocal answer, failure
            try:
                answer = await turn(prompt)
            except AppError as exc:
                failure = exc
            except Exception as exc:
                failure = exc
            finally:
                # The turn is over, so there is nothing left to watch for.
                group.cancel_scope.cancel()

        async def watch() -> None:
            nonlocal disconnected
            await transport.wait_for_disconnect(request)
            disconnected = True
            group.cancel_scope.cancel()

        group.start_soon(run)
        group.start_soon(watch)

    if disconnected:
        # Nobody is left to answer, but the turn was cancelled and the surface
        # is free again — which is what the next caller needs to know.
        raise AppError(
            ErrorKind.cancelled,
            "the caller disconnected before the reply was ready, so the turn was "
            "cancelled and the ChatGPT surface is free again",
        )
    if failure is not None:
        raise failure
    return answer if answer is not None else ""


def create_app(turn: WhatAnswers, *, token: str = "") -> Litestar:
    """The Litestar application of the Anthropic-compatible endpoint.

    `turn` answers a prompt with the reply — text, or content blocks. It is
    injected: the endpoint is a protocol, and the browser channel behind it
    is the composition root's business.

    `token` is the shared secret a caller must present as a Bearer token. An
    empty token means no check, which is only ever right on loopback — the
    composition root is what enforces that, and says so when it cannot.
    """

    @get("/v1/models")
    async def models(request: Request) -> Response[Any]:
        """The one model this endpoint is.

        The same gate as `messages`: a protected endpoint that answers part of
        its surface without credentials hides a misconfigured client instead of
        failing it.
        """
        denied = transport.denied(request, token)
        if denied is not None:
            return denied
        return Response({"object": "list", "data": [MODEL_ENTRY]})

    @post("/v1/messages", status_code=200)
    async def messages(request: Request) -> Response[Any]:
        """Translate, answer, translate back — or say why not."""
        denied = transport.denied(request, token)
        if denied is not None:
            return denied
        try:
            raw = await transport.read_body(request)
        except transport.BodyTooLarge:
            return transport.bad_request("the body is too large")
        except transport.BodyTimeout:
            return transport.body_timeout()
        try:
            # Decode first: `json.loads` on bytes raises `UnicodeDecodeError`
            # for a body that is not UTF-8 — a decode error, not a JSON error —
            # and that would otherwise escape as a 500 instead of the
            # contract's 400.
            payload = tool_protocol.strict_json(raw.decode("utf-8") or "")
        except UnicodeDecodeError as error:
            return transport.bad_request(f"the body is not UTF-8 ({error.reason})")
        except json.JSONDecodeError as error:
            return transport.bad_request(str(error))
        except ValueError as error:
            # `parse_constant` refuses a non-JSON constant by raising, and that
            # is a malformed body like any other.
            return transport.bad_request(str(error))
        if not isinstance(payload, Mapping):
            return transport.bad_request("not an object")
        try:
            body = anthropic.MessagesRequest.model_validate(payload)
        except ValidationError as error:
            return transport.bad_request(anthropic.invalid(error))

        # The catalog is compiled ONCE, here, before the browser is touched: a
        # request whose tools cannot be used is refused without spending a
        # ChatGPT turn, and the same object feeds the prompt and the reply
        # check — so the tools the model is shown are the tools a call is
        # validated against.
        try:
            tools = tool_protocol.catalog(body.tools or ())
        except tool_protocol.CatalogError as error:
            return transport.bad_request(str(error))

        try:
            answer = await _answer_the_turn(request, turn, anthropic.prompt(body, tools=tools))
        except AppError as error:
            # A channel failure is a 200 with an explanatory text block: the
            # caller sees it in the conversation instead of crashing.
            answer = f"[chatgpt-use serve error] {error.message}"

        blocks = anthropic.blocks(answer, tools=tools)
        # One id per response, and the caller's own model echoed back.
        message_id = anthropic.next_message_id()
        if body.stream:
            # Buffered on purpose: `answer` is already complete, because the
            # channel returns a finished reply. The events are handed over as a
            # stream so Litestar owns the response lifecycle, but nothing is
            # incremental here — `STREAMING_NOTE` says so, and the contract's
            # own note states it too.
            events = [
                chunk
                for chunk in anthropic.sse_body(
                    blocks, message_id=message_id, model=body.model
                ).split("\n\n")
                if chunk
            ]
            return Stream(
                (f"{event}\n\n" for event in events),
                media_type="text/event-stream",
                headers={"content-type": "text/event-stream"},
            )
        return Response(anthropic.message(blocks, message_id=message_id, model=body.model))

    def not_found(request: Request, _exc: Exception) -> Response[dict[str, Any]]:
        """The contract's 404: the body names the method and the path."""
        return Response(
            anthropic.error_body(
                f"Unknown endpoint: {request.method} {request.url.path}", "not_found_error"
            ),
            status_code=404,
        )

    return Litestar(
        route_handlers=[models, messages],
        exception_handlers={404: not_found},
        # The endpoint is a local adapter, not a service: no OpenAPI document
        # is served for it, and no request logging is set up here — the CLI
        # owns what the user sees.
        openapi_config=None,
    )
