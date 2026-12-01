"""The Anthropic-compatible endpoint: Litestar owns the HTTP (issue #19).

`docs/contract/contract.json` → `serve` is the arbiter: the routes, the
request shape, the message and the error bodies, and the order of the SSE
events. Litestar owns the server lifecycle, the routing, the request parsing
and the response lifecycle; this module owns only what is specific to the
endpoint — the request schemas, the translation of a request into one prompt,
and the mapping of an answer back into Anthropic's shapes.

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

from litestar import Litestar, Request, Response, get, post
from litestar.response import Stream
from pydantic import BaseModel, ConfigDict, ValidationError

from ...domain.errors import AppError
from . import tool_protocol

__all__ = [
    "MAX_BODY_BYTES",
    "MESSAGE_ID",
    "MODEL_ENTRY",
    "MODEL_ID",
    "UNSUPPORTED",
    "WhatAnswers",
    "create_app",
    "sse_body",
]

#: The model the endpoint answers with, and the message id it hands out.
MODEL_ID = "claude-sonnet-4-5"
MESSAGE_ID = "msg_0000000000000001"

#: How big a request body the endpoint accepts. A body above it is refused
#: instead of buffered: one client must not be able to exhaust the process.
MAX_BODY_BYTES = 1_000_000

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

#: What answers a request: the prompt, and the answer.
#:
#: The answer is the text of the reply, or the content blocks of an Anthropic
#: message (a tool use among them).
WhatAnswers = Callable[[str], Awaitable[str | Sequence[Mapping[str, Any]]]]


def _blocks(answer: str | Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The content blocks of an answer: a text answer is one text block."""
    if isinstance(answer, str):
        return [{"type": "text", "text": answer}]
    return [dict(block) for block in answer]


def _stop_reason(blocks: list[dict[str, Any]]) -> str:
    """`tool_use` when the reply calls a tool, `end_turn` otherwise."""
    return "tool_use" if any(b.get("type") == "tool_use" for b in blocks) else "end_turn"


def _message(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """The Anthropic message the endpoint answers with."""
    return {
        "id": MESSAGE_ID,
        "type": "message",
        "role": "assistant",
        "model": MODEL_ID,
        "content": blocks,
        "stop_reason": _stop_reason(blocks),
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def _error(message: str, kind: str) -> dict[str, Any]:
    """The Anthropic error body."""
    return {"type": "error", "error": {"type": kind, "message": message}}


def _event(name: str, data: Mapping[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def sse_body(blocks: str | Sequence[Mapping[str, Any]]) -> str:
    """The SSE stream of a message, in the order the contract fixes.

    The whole reply is computed first, then every event is written at once.
    """
    content = _blocks(blocks)
    start = {
        "type": "message_start",
        "message": {
            "type": "message",
            "id": MESSAGE_ID,
            "role": "assistant",
            "model": MODEL_ID,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }
    events = [_event("message_start", start)]
    for index, block in enumerate(content):
        # The payload of a block arrives in the delta, not in the start: the
        # text of a text block, the input of a tool use.
        kind = block.get("type")
        if kind == "text":
            opening = {"type": "text", "text": ""}
        elif kind == "tool_use":
            opening = {
                "type": "tool_use",
                "id": block.get("id", ""),
                "name": block.get("name", ""),
                "input": {},
            }
        else:
            opening = block
        events.append(
            _event(
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": opening},
            )
        )
    events.append(_event("ping", {"type": "ping"}))
    for index, block in enumerate(content):
        kind = block.get("type")
        if kind == "text":
            delta: dict[str, Any] | None = {"type": "text_delta", "text": block.get("text", "")}
        elif kind == "tool_use":
            # The Anthropic stream carries the tool input as JSON pieces.
            delta = {
                "type": "input_json_delta",
                "partial_json": json.dumps(block.get("input", {}), separators=(",", ":")),
            }
        else:
            delta = None
        if delta is not None:
            events.append(
                _event(
                    "content_block_delta",
                    {"type": "content_block_delta", "index": index, "delta": delta},
                )
            )
    for index, _ in enumerate(content):
        events.append(_event("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        _event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": _stop_reason(content), "stop_sequence": None},
                "usage": {"output_tokens": 0},
            },
        )
    )
    events.append(_event("message_stop", {"type": "message_stop"}))
    return "".join(events)


# -- the request shapes ------------------------------------------------------


class Message(BaseModel):
    """One message of a request."""

    model_config = ConfigDict(extra="ignore", strict=True)

    role: str
    content: str | list[dict[str, Any]]


class MessagesRequest(BaseModel):
    """The body of a `/v1/messages` request.

    `contract.json` → `serve.endpoint.request`: the model and the messages are
    required, the content of a message is a string or an array of blocks, and
    the unknown fields are ignored.

    The model is strict: the wire says what the fields are, so a value of
    another type is a bad request instead of a silent coercion. The unknown
    fields are still ignored — the contract says so, and a client is free to
    send the fields of `UNSUPPORTED` without being refused.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    model: str
    messages: list[Message]
    stream: bool = False
    system: str | list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None


def _invalid(error: ValidationError) -> str:
    """The first problem of a request body, in one line."""
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else str(first["msg"])


def _task(request: MessagesRequest) -> str:
    """The task of a request: the last message of the user.

    The Rust reference takes the last user message as the task the tool
    protocol is built around (`src/cmd/serve.rs`).
    """
    for message in reversed(request.messages):
        if message.role == "user":
            text = _message_text(message)
            if text:
                return text
    return "Respond to the conversation."


def _prompt(request: MessagesRequest) -> str:
    """The prompt of a request: the tool protocol, the system text, the messages.

    The transcript keeps the roles: a request that alternates a user and an
    assistant message reaches the channel as distinct parts, so a reply of the
    assistant is never read as an instruction of the user.

    A request with tools carries the **tool protocol** — the catalog with the
    input schema of every tool and the rules of the call — not the names of
    the tools: the model cannot call a tool whose arguments it cannot see.
    """
    parts: list[str] = []
    if request.tools:
        parts.append(tool_protocol.system_prompt(request.tools, _task(request)))
    system = request.system
    if isinstance(system, str):
        parts.append(system)
    elif isinstance(system, list):
        parts.extend(str(block.get("text", "")) for block in system if isinstance(block, Mapping))
    for message in request.messages:
        body = _message_text(message)
        if body:
            parts.append(f"[{message.role.upper()}]\n{body}")
    return "\n\n".join(part for part in parts if part)


def _message_text(message: Message) -> str:
    """The text of a message: the string itself, or its blocks.

    A block that is not a text block is still rendered as text, the way the
    Rust reference does it (`src/cmd/serve.rs`): a tool call and a tool result
    are part of the transcript and must not disappear from it.
    """
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if not isinstance(block, Mapping):
            continue
        kind = block.get("type")
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "tool_use":
            parts.append(
                f"[assistant called tool {block.get('name', '')} (id={block.get('id', '')})]\n"
                f"Input: {json.dumps(block.get('input', {}), sort_keys=True)}"
            )
        elif kind == "tool_result":
            parts.append(
                f"[tool result for id={block.get('tool_use_id', '')}]\n"
                f"{_tool_result_text(block.get('content', ''))}"
            )
    return "\n\n".join(part for part in parts if part)


def _tool_result_text(content: Any) -> str:
    """The text of a tool result: a string, or the text of its blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(block.get("text", ""))
            for block in content
            if isinstance(block, Mapping) and block.get("type") == "text"
        )
    return ""


class _BodyTooLarge(Exception):
    """The request body is bigger than the endpoint accepts."""


async def _read_body(request: Request) -> bytes:
    """The body of the request, read up to `MAX_BODY_BYTES` and no further.

    Litestar can hand over the parsed body, but only after buffering whatever
    arrived. The contract refuses a bigger body instead of keeping it, so the
    limit is applied to the stream as it comes in: one client cannot exhaust
    the process with a body it never finishes sending.
    """
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise _BodyTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def _bad_request(message: str) -> Response[dict[str, Any]]:
    """The contract's 400: the error envelope, `invalid_request_error`."""
    return Response(
        _error(f"Failed to parse request body: {message}", "invalid_request_error"),
        status_code=400,
    )


def create_app(turn: WhatAnswers) -> Litestar:
    """The Litestar application of the Anthropic-compatible endpoint.

    `turn` answers a prompt with the reply — text, or content blocks. It is
    injected: the endpoint is a protocol, and the browser channel behind it
    is the composition root's business.
    """

    @get("/v1/models")
    async def models() -> dict[str, Any]:
        """The one model this endpoint is."""
        return {"object": "list", "data": [MODEL_ENTRY]}

    @post("/v1/messages", status_code=200)
    async def messages(request: Request) -> Response[Any]:
        """Translate, answer, translate back — or say why not."""
        try:
            raw = await _read_body(request)
        except _BodyTooLarge:
            return _bad_request("the body is too large")
        try:
            payload = json.loads(raw or b"")
        except json.JSONDecodeError as error:
            return _bad_request(str(error))
        if not isinstance(payload, Mapping):
            return _bad_request("not an object")
        try:
            body = MessagesRequest.model_validate(payload)
        except ValidationError as error:
            return _bad_request(_invalid(error))

        try:
            answer = await turn(_prompt(body))
        except AppError as error:
            # A channel failure is a 200 with an explanatory text block: the
            # caller sees it in the conversation instead of crashing.
            answer = f"[chatgpt-use serve error] {error.message}"

        blocks = _blocks(answer)
        if body.stream:
            # The events are handed over as a stream, which is what an ASGI
            # server needs to write them one at a time: Litestar owns the
            # response lifecycle, and the contract fixes the bytes.
            events = [chunk for chunk in sse_body(blocks).split("\n\n") if chunk]
            return Stream(
                (f"{event}\n\n" for event in events),
                media_type="text/event-stream",
                headers={"content-type": "text/event-stream"},
            )
        return Response(_message(blocks))

    def not_found(request: Request, _exc: Exception) -> Response[dict[str, Any]]:
        """The contract's 404: the body names the method and the path."""
        return Response(
            _error(f"Unknown endpoint: {request.method} {request.url.path}", "not_found_error"),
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
