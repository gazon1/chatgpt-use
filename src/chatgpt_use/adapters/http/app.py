"""The Anthropic-compatible endpoint (issue #12).

`docs/contract/contract.json` → `serve` is the arbiter: the routes, the
request shape, the message and the error bodies, and the order of the SSE
events.

This module is the **protocol layer** of the adapter. It knows the wire; it
does not know how a turn is executed. What answers a request is injected
(`Turn`), because the browser channel lands with #15 — the protocol does not
wait for it.

The Rust reference is `src/cmd/serve.rs`; this is its port, and the
protocol-level tests in `tests/python/test_http_protocol.py` drive it with a
real HTTP client.

The endpoint is a plain ASGI application: the contract fixes the bodies byte
for byte (the message, the error bodies, the SSE stream), and the channel
behind it lands with #15. ADR 0001 wants Litestar for the full endpoint — #19
builds it on the framework, with the same contract and the same tests.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from ...domain.errors import AppError
from . import tool_protocol

__all__ = ["MAX_BODY_BYTES", "MESSAGE_ID", "MODEL_ID", "Turn", "create_app", "sse_body"]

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

#: What answers a request: the prompt, and the answer.
#:
#: The answer is the text of the reply, or the content blocks of an Anthropic
#: message (a tool use among them).
Turn = Callable[[str], Awaitable[str | Sequence[Mapping[str, Any]]]]


def _blocks(answer: str | Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The content blocks of an answer: a text answer is one text block."""
    if isinstance(answer, str):
        return [{"type": "text", "text": answer}]
    return [dict(block) for block in answer]


def _message(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """The Anthropic message the endpoint answers with."""
    tool_use = any(block.get("type") == "tool_use" for block in blocks)
    return {
        "id": MESSAGE_ID,
        "type": "message",
        "role": "assistant",
        "model": MODEL_ID,
        "content": blocks,
        "stop_reason": "tool_use" if tool_use else "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def _error(message: str, kind: str) -> dict[str, Any]:
    """The Anthropic error body."""
    return {"type": "error", "error": {"type": kind, "message": message}}


def sse_body(blocks: str | Sequence[Mapping[str, Any]]) -> str:
    """The SSE stream of a message, in the order the contract fixes.

    The whole reply is computed first, then every event is written at once.
    """
    content = _blocks(blocks)
    stop_reason = "tool_use" if any(b.get("type") == "tool_use" for b in content) else "end_turn"
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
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
            },
        ),
    ]
    for index, block in enumerate(content):
        # The payload of a block arrives in the delta, not in the start: the
        # text of a text block, the input of a tool use.
        kind = block.get("type")
        if kind == "text":
            start = {"type": "text", "text": ""}
        elif kind == "tool_use":
            start = {
                "type": "tool_use",
                "id": block.get("id", ""),
                "name": block.get("name", ""),
                "input": {},
            }
        else:
            start = block
        events.append(
            (
                "content_block_start",
                {"type": "content_block_start", "index": index, "content_block": start},
            )
        )
    events.append(("ping", {"type": "ping"}))
    for index, block in enumerate(content):
        kind = block.get("type")
        if kind == "text":
            delta = {"type": "text_delta", "text": block.get("text", "")}
        elif kind == "tool_use":
            # The Anthropic stream carries the tool input as JSON pieces.
            delta = {
                "type": "input_json_delta",
                "partial_json": json.dumps(block.get("input", {}), separators=(",", ":")),
            }
        else:
            continue
        events.append(
            (
                "content_block_delta",
                {"type": "content_block_delta", "index": index, "delta": delta},
            )
        )
    for index, _ in enumerate(content):
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(
        (
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": 0},
            },
        )
    )
    events.append(("message_stop", {"type": "message_stop"}))
    return "".join(
        f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
        for name, data in events
    )


class _Message(BaseModel):
    """One message of a request."""

    model_config = ConfigDict(extra="ignore", strict=True)

    role: str
    content: str | list[dict[str, Any]]


class _Request(BaseModel):
    """The body of a `/v1/messages` request.

    `contract.json` → `serve.endpoint.request`: the model and the messages are
    required, the content of a message is a string or an array of blocks, and
    the unknown fields are ignored.

    The models are strict: the wire says what the fields are, so a value of
    another type is a bad request instead of a silent coercion. The unknown
    fields are still ignored — the contract says so.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    model: str
    messages: list[_Message]
    stream: bool = False
    system: str | list[dict[str, Any]] | None = None
    tools: list[dict[str, Any]] | None = None


def _invalid(error: ValidationError) -> str:
    """The first problem of a request body, in one line."""
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else str(first["msg"])


def _task(request: _Request) -> str:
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


def _prompt(request: _Request) -> str:
    """The prompt of a request: the tool protocol, the system text, the messages.

    The transcript keeps the roles: a request that alternates a user and an
    assistant message reaches the channel as distinct parts, so a reply of
    the assistant is never read as an instruction of the user. The Rust
    reference prefixes a message with its role (`src/cmd/serve.rs`).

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


def _message_text(message: _Message) -> str:
    """The text of a message: the string itself, or its blocks.

    A block that is not a text block is still rendered as text, the way the
    Rust reference does it (`src/cmd/serve.rs`): a tool call and a tool
    result are part of the transcript and must not disappear from it.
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


async def _read_body(receive: Callable[[], Awaitable[Mapping[str, Any]]]) -> bytes:
    """The body of the request.

    The body is read up to `MAX_BODY_BYTES` and no further: an endpoint that
    buffers whatever arrives can be exhausted by one client, so a bigger body
    is refused before it is kept in memory.
    """
    chunks: list[bytes] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            break
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise _BodyTooLarge
        chunks.append(chunk)
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


async def _send_json(send: Callable[..., Awaitable[None]], status: int, body: Any) -> None:
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


async def _send_text(
    send: Callable[..., Awaitable[None]], status: int, body: str, content_type: bytes
) -> None:
    payload = body.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", content_type),
                (b"content-length", str(len(payload)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def create_app(turn: Turn) -> Callable[..., Awaitable[None]]:
    """The ASGI application of the Anthropic-compatible endpoint.

    `turn` answers a prompt with the text of the reply. It is injected: the
    endpoint is a protocol, and the channel behind it is #15's business.
    """

    async def app(
        scope: Mapping[str, Any],
        receive: Callable[[], Awaitable[Mapping[str, Any]]],
        send: Callable[..., Awaitable[None]],
    ) -> None:
        method = scope.get("method", "GET")
        path = scope.get("path", "/")

        if method == "GET" and path == "/v1/models":
            await _send_json(send, 200, {"object": "list", "data": [MODEL_ENTRY]})
            return

        if method == "POST" and path == "/v1/messages":
            try:
                raw = await _read_body(receive)
            except _BodyTooLarge:
                # The contract's bad request: a body the endpoint cannot take
                # is a 400 with the error shape, not a buffer that grows.
                await _send_json(
                    send,
                    400,
                    _error(
                        "Failed to parse request body: the body is too large",
                        "invalid_request_error",
                    ),
                )
                return
            try:
                body = json.loads(raw or b"")
            except json.JSONDecodeError as error:
                await _send_json(
                    send,
                    400,
                    _error(f"Failed to parse request body: {error}", "invalid_request_error"),
                )
                return
            if not isinstance(body, Mapping):
                await _send_json(
                    send,
                    400,
                    _error("Failed to parse request body: not an object", "invalid_request_error"),
                )
                return
            try:
                request = _Request.model_validate(body)
            except ValidationError as error:
                await _send_json(
                    send,
                    400,
                    _error(
                        f"Failed to parse request body: {_invalid(error)}", "invalid_request_error"
                    ),
                )
                return

            try:
                answer = await turn(_prompt(request))
            except AppError as error:
                # A channel failure is a 200 with an explanatory text block:
                # the caller sees it in the conversation instead of crashing.
                answer = f"[chatgpt-use serve error] {error.message}"

            blocks = _blocks(answer)
            if request.stream:
                await _send_text(send, 200, sse_body(blocks), b"text/event-stream")
                return
            await _send_json(send, 200, _message(blocks))
            return

        await _send_json(
            send,
            404,
            _error(f"Unknown endpoint: {method} {path}", "not_found_error"),
        )

    return app
