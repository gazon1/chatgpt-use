"""The Anthropic translation: request in, message out — no HTTP anywhere.

This is the protocol half of the endpoint, split from the transport (Litestar,
the socket, the body limit, the bearer check) so the translation can be tested
without a server and read without the framework in the way:

- `MessagesRequest` is the validated request shape;
- `prompt()` turns a request into the one prompt the ChatGPT channel takes;
- `blocks()` turns the channel's answer back into Anthropic content blocks,
  parsing the text tool-call protocol when the request advertised tools;
- `message()` and `sse_body()` render the reply in the shapes `contract.json`
  fixes, byte for byte.

Nothing here knows about routes, headers or status codes.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PlainValidator,
    ValidationError,
)

from . import tool_protocol


@dataclass(frozen=True, slots=True)
class ToolUse:
    """One Anthropic `tool_use` content block, as a typed object.

    The wire shape is `{"type": "tool_use", "id": ..., "name": ..., "input": ...}`;
    it is a type here so a caller cannot build one from an unvalidated call.
    """

    id: str
    name: str
    input: dict[str, Any]

    def to_wire(self) -> dict[str, Any]:
        """The block as the API spells it."""
        return {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}


__all__ = [
    "MESSAGE_ID",
    "MESSAGE_ID_PREFIX",
    "MODEL_ID",
    "MessagesRequest",
    "ToolUse",
    "blocks",
    "message",
    "next_message_id",
    "prompt",
    "sse_body",
    "stop_reason",
    "tool_use_blocks",
]

#: The model the endpoint answers with, and the message id it hands out.
MODEL_ID = "claude-sonnet-4-5"
MESSAGE_ID = "msg_0000000000000001"

#: The id every message the endpoint hands out starts with. The rest is the
#: request's own counter, so two turns are never one message to a client, a log
#: or a trace (the Rust reference does the same: `next_msg_id`).
MESSAGE_ID_PREFIX = "msg_"

#: The counter behind `next_message_id`. Process-wide and monotonic: ids only
#: have to be unique, not predictable.
_message_counter = itertools.count(1)


def next_message_id() -> str:
    """A fresh message id, for one response."""
    return f"{MESSAGE_ID_PREFIX}{next(_message_counter):016x}"


def tool_use_blocks(answer: str, *, tools: Sequence[Any] = ()) -> list[ToolUse] | None:
    """The `tool_use` blocks of a reply that carries the protocol envelope.

    `None` means the reply is a plain answer — including when the envelope was
    malformed or named a tool this request never advertised: nothing partially
    valid is ever handed on. This is the half that makes the advertised tool
    workflow real: the channel returns TEXT, and an Anthropic client only acts
    on a `tool_use` block.
    """
    reply_obj = tool_protocol.parse_reply(answer, tools=tools)
    if not reply_obj.calls:
        return None
    return [ToolUse(id=call.id, name=call.name, input=call.input) for call in reply_obj.calls]


def blocks(
    answer: str | Sequence[Mapping[str, Any]],
    *,
    tools: Sequence[Any] = (),
) -> list[dict[str, Any]]:
    """The content blocks of an answer.

    A string is ChatGPT's own reply. When the request advertised tools, that
    text may carry the protocol's `tool_calls` envelope — and an Anthropic
    client only acts on a `tool_use` block, so the envelope is parsed here, at
    the protocol boundary, and re-encoded. Without this the endpoint would
    advertise a tool workflow it never delivers: the caller would get JSON in a
    text block and never run the tool.
    """
    if isinstance(answer, str):
        if not tools:
            return [{"type": "text", "text": answer}]
        uses = tool_use_blocks(answer, tools=tools)
        if uses is None:
            return [{"type": "text", "text": answer}]
        return [use.to_wire() for use in uses]
    return [dict(block) for block in answer]


def stop_reason(blocks: list[dict[str, Any]]) -> str:
    """`tool_use` when the reply calls a tool, `end_turn` otherwise."""
    return "tool_use" if any(b.get("type") == "tool_use" for b in blocks) else "end_turn"


def message(
    blocks: list[dict[str, Any]],
    *,
    message_id: str = MESSAGE_ID,
    model: str = MODEL_ID,
) -> dict[str, Any]:
    """The Anthropic message the endpoint answers with.

    `model` is the model the CALLER asked for, echoed back the way the Rust
    reference does (`req_body.model`): a client matches a reply to its request
    by that field, and answering with a different name than the one requested
    is how a client decides it was served by something else.
    """
    return {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": blocks,
        "stop_reason": stop_reason(blocks),
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def error_body(message: str, kind: str) -> dict[str, Any]:
    """The Anthropic error body."""
    return {"type": "error", "error": {"type": kind, "message": message}}


def _event(name: str, data: Mapping[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def sse_body(
    answer: str | Sequence[Mapping[str, Any]],
    *,
    message_id: str = MESSAGE_ID,
    model: str = MODEL_ID,
) -> str:
    """The SSE stream of a message, in the order the contract fixes.

    The whole reply is computed first, then every event is written at once.
    """
    content = blocks(answer)
    start = {
        "type": "message_start",
        "message": {
            "type": "message",
            "id": message_id,
            "role": "assistant",
            "model": model,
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
                "delta": {"stop_reason": stop_reason(content), "stop_sequence": None},
                "usage": {"output_tokens": 0},
            },
        )
    )
    events.append(_event("message_stop", {"type": "message_stop"}))
    return "".join(events)


# -- the request shapes ------------------------------------------------------


class TextBlock(BaseModel):
    """A text block: the one kind every caller sends."""

    model_config = ConfigDict(extra="ignore", strict=True)

    type: Literal["text"]
    text: str


class ToolUseBlock(BaseModel):
    """A tool call the caller's agent made, replayed back to us."""

    model_config = ConfigDict(extra="ignore", strict=True)

    type: Literal["tool_use"]
    id: str
    name: str
    input: dict[str, Any] = Field(default_factory=dict)


class ToolResultBlock(BaseModel):
    """The result of a tool call, as the caller reports it."""

    model_config = ConfigDict(extra="ignore", strict=True)

    type: Literal["tool_result"]
    tool_use_id: str
    content: str | list[TextBlock] = ""
    is_error: bool = False


#: The kinds of content block this endpoint can carry to the model.
SUPPORTED_BLOCKS: tuple[str, ...] = ("text", "tool_use", "tool_result")


def _parse_block(value: Any) -> TextBlock | ToolUseBlock | ToolResultBlock:
    """Pick the block model for one content block, or say why it is refused.

    A block this endpoint cannot carry — an image, a document, a thinking
    block — is refused HERE rather than dropped. A block that vanished between
    the request and the prompt would have the model answer as if the caller had
    never attached it: a wrong answer that looks like a right one.
    """
    if isinstance(value, BaseModel):
        value = value.model_dump()
    if not isinstance(value, Mapping):
        raise ValueError("a content block must be an object")
    kind = value.get("type")
    model = _BLOCKS.get(kind) if isinstance(kind, str) else None
    if model is None:
        raise ValueError(
            f"unsupported content block type {kind!r}: this endpoint carries "
            f"{', '.join(SUPPORTED_BLOCKS)} blocks, and silently dropping one "
            "would answer a different question"
        )
    return model.model_validate(value)  # type: ignore[return-value]


_BLOCKS: dict[str, type[BaseModel]] = {
    "text": TextBlock,
    "tool_use": ToolUseBlock,
    "tool_result": ToolResultBlock,
}

#: A content block this endpoint can carry to the model.
#:
#: The validator is the whole parse: it picks the model for the block's `type`
#: and returns it, so an unsupported kind is refused with a message that names
#: the problem instead of one from an unrelated union branch.
Block = Annotated[
    TextBlock | ToolUseBlock | ToolResultBlock,
    PlainValidator(_parse_block),
]


def _parse_content(value: Any) -> str | list[Any]:
    """A message's content: a plain string, or a list of supported blocks.

    One function rather than a `str | list[Block]` annotation, so a refused
    block reports its own reason instead of the union's "should be a string".
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_parse_block(item) for item in value]
    raise ValueError("content must be a string or an array of content blocks")


#: The content of a message: a plain string, or the supported blocks.
Content = Annotated[str | list[Any], PlainValidator(_parse_content)]


class Message(BaseModel):
    """One message of a request."""

    model_config = ConfigDict(extra="ignore", strict=True)

    role: Literal["user", "assistant"]
    content: Content


class Tool(BaseModel):
    """A tool the caller advertises, with the schema its arguments must fit."""

    model_config = ConfigDict(extra="ignore", strict=True)

    name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=dict)


class MessagesRequest(BaseModel):
    """The body of a `/v1/messages` request.

    `contract.json` → `serve.endpoint.request`: the model and the messages are
    required, the content of a message is a string or an array of blocks, and
    the unknown fields are ignored.

    The models are strict, and they check what the endpoint actually supports
    rather than only the outer shape: a role is `user` or `assistant` (not any
    string that happens to serialize), at least one message is required, a
    block is one of the three kinds that survive the trip to the prompt, and a
    tool carries the `input_schema` its calls are checked against. Everything
    else is the contract's 400 — an accepted request is a promise that nothing
    was quietly dropped.

    Unknown fields are still ignored: a client may send the sampling controls
    of `UNSUPPORTED` without being refused, because they do not change what the
    endpoint answers.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    model: str
    messages: Annotated[list[Message], Field(min_length=1)]
    stream: bool = False
    system: str | list[TextBlock] | None = None
    tools: list[Tool] | None = None


def invalid(error: ValidationError) -> str:
    """The first problem of a request body, in one line."""
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    return f"{where}: {first['msg']}" if where else str(first["msg"])


def task(request: MessagesRequest) -> str:
    """The task of a request: the last message of the user.

    The Rust reference takes the last user message as the task the tool
    protocol is built around (`src/cmd/serve.rs`).
    """
    for message in reversed(request.messages):
        if message.role == "user":
            text = message_text(message)
            if text:
                return text
    return "Respond to the conversation."


def prompt(request: MessagesRequest) -> str:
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
        parts.append(tool_protocol.system_prompt(request.tools, task(request)))
    system = request.system
    if isinstance(system, str):
        parts.append(system)
    elif isinstance(system, list):
        # Typed text blocks: a block of another kind was refused at the
        # boundary, so there is nothing here to skip.
        parts.extend(block.text for block in system if block.text)
    for message in request.messages:
        body = message_text(message)
        if body:
            parts.append(f"[{message.role.upper()}]\n{body}")
    return "\n\n".join(part for part in parts if part)


def message_text(message: Message) -> str:
    """The text of a message: the string itself, or its blocks.

    Every supported block renders as text, the way the Rust reference does it
    (`src/cmd/serve.rs`): a tool call and a tool result are part of the
    transcript and must not disappear from it. Blocks are typed, so there is no
    unhandled kind left to skip.
    """
    content = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
        elif isinstance(block, ToolUseBlock):
            parts.append(
                f"[assistant called tool {block.name} (id={block.id})]\n"
                f"Input: {json.dumps(block.input, sort_keys=True)}"
            )
        elif isinstance(block, ToolResultBlock):
            parts.append(
                f"[tool result for id={block.tool_use_id}]\n{tool_result_text(block.content)}"
            )
    return "\n\n".join(part for part in parts if part)


def tool_result_text(content: str | list[TextBlock]) -> str:
    """The text of a tool result: a string, or the text of its blocks."""
    if isinstance(content, str):
        return content
    return "\n".join(block.text for block in content)
