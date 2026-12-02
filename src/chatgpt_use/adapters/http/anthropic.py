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
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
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


def tool_use_blocks(
    answer: str, *, tools: Mapping[str, tool_protocol.Advertised] | None = None
) -> list[ToolUse] | None:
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
    tools: Mapping[str, tool_protocol.Advertised] | None = None,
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
    #: The id and the name identify the call: an empty one is not a call, and
    #: a tool result that points at it could never be matched.
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    #: The arguments of the call. REQUIRED, like the API says: a call without
    #: them is not a call with empty arguments, it is a call the caller did not
    #: say. `{}` is a call with no arguments, and it is accepted.
    input: dict[str, Any]


class ToolResultBlock(BaseModel):
    """The result of a tool call, as the caller reports it."""

    model_config = ConfigDict(extra="ignore", strict=True)

    type: Literal["tool_result"]
    #: The call this result answers. An empty one answers nothing.
    tool_use_id: str = Field(min_length=1)
    #: What the tool returned. REQUIRED, like the API says: a result with no
    #: content is not a result the tool printed nothing, it is a result the
    #: caller did not send — and the model cannot tell the two apart. `""` is a
    #: result with no output, and it is accepted.
    content: str | list[TextBlock]
    is_error: bool = False


#: The kinds of content block this endpoint can carry to the model.
#:
#: A discriminated union, not a hand-written dispatcher: Pydantic picks the
#: model by `type`, checks its fields, and refuses an unknown tag itself. The
#: refusal names the tag and the tags it would have accepted, which is the
#: message a caller needs — a block this endpoint cannot carry is REFUSED, not
#: dropped, because a block that vanished before the prompt would have the model
#: answer as if the caller had never attached it.
Block = Annotated[
    TextBlock | ToolUseBlock | ToolResultBlock,
    Field(discriminator="type"),
]

#: The content of a message: a plain string, or a non-empty array of blocks.
Content = str | Annotated[list[Block], Field(min_length=1)]


#: Which block kinds each role may carry. A `tool_use` is the assistant
#: acting; a `tool_result` is the user reporting what happened to it. Sending
#: one under the other role is a request that reads as a transcript but is not
#: one — the model would see its own tool call labelled as the user's words.
_ROLE_BLOCKS: dict[str, tuple[type, ...]] = {
    "assistant": (TextBlock, ToolUseBlock),
    "user": (TextBlock, ToolResultBlock),
}


class Message(BaseModel):
    """One message of a request.

    The role and the blocks are checked TOGETHER, not just separately: each is
    valid on its own, and the pair is what a transcript means.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    role: Literal["user", "assistant"]
    content: Content

    @model_validator(mode="after")
    def _blocks_fit_the_role(self) -> Message:
        """Refuse a block that belongs to the other role."""
        if isinstance(self.content, str):
            return self
        allowed = _ROLE_BLOCKS[self.role]
        for block in self.content:
            if not isinstance(block, allowed):
                raise ValueError(
                    f"a {type(block).__name__} is not valid in a {self.role!r} message: "
                    f"{self.role} carries " + ", ".join(kind.__name__ for kind in allowed)
                )
        return self


def _transcript_fits(messages: Sequence[Message]) -> None:
    """Refuse a transcript whose tool results answer no real call.

    Every block of a message can be well-formed and the transcript still be
    nonsense: a result that answers nothing, a result that answers the same
    call twice, one call id used for two calls, a result that comes before
    the call it answers. The endpoint would turn all of them into plain text
    and hand it to the model — so the model would read an exchange that never
    happened, and the caller would find out only from the reply.

    The walk is over the messages in their ORIGINAL order, and the calls seen
    so far are the only ones a result may point at: that is what makes "the
    result came before the call" the same failure as "the result answers
    nothing".
    """
    calls: set[str] = set()
    answered: set[str] = set()
    for message in messages:
        if isinstance(message.content, str):
            continue
        for block in message.content:
            if isinstance(block, ToolUseBlock):
                if block.id in calls:
                    raise ValueError(
                        f"the tool call id {block.id!r} is used twice: every call needs its own id"
                    )
                calls.add(block.id)
            elif isinstance(block, ToolResultBlock):
                if block.tool_use_id not in calls:
                    raise ValueError(
                        f"the tool result {block.tool_use_id!r} answers a tool call that "
                        "was not made before it: a result must follow the call it answers"
                    )
                if block.tool_use_id in answered:
                    raise ValueError(
                        f"the tool call {block.tool_use_id!r} is answered twice: "
                        "one result answers one call"
                    )
                answered.add(block.tool_use_id)


def _object_schema(value: dict[str, Any]) -> dict[str, Any]:
    """Require a JSON Schema that describes an object, and return it unchanged.

    A tool's arguments are an object, so a schema for anything else cannot
    describe them. A validator must return the value it validated — returning
    the check's own verdict would replace the schema with a boolean.
    """
    if value.get("type", "object") != "object":
        raise ValueError(
            f"a tool's input_schema must describe an object, not {value.get('type')!r}"
        )
    return value


class Tool(BaseModel):
    """A tool the caller advertises, with the schema its arguments must fit.

    `input_schema` is required: a call whose arguments cannot be checked is a
    call the caller's own tool would reject, and the endpoint would have no way
    to know. The schema is also where the model learns the arguments, so the
    prompt cannot be built properly without it.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    name: Annotated[str, Field(min_length=1)]
    description: str = ""
    input_schema: Annotated[dict[str, Any], AfterValidator(_object_schema)]


class MessagesRequest(BaseModel):
    """The body of a `/v1/messages` request.

    `contract.json` → `serve.endpoint.request` is the source of truth: the
    model and the messages are required, the content of a message is a string
    or an array of blocks, and the unknown fields are ignored.

    The models are strict, and they check what the endpoint actually supports
    rather than only the outer shape: a role is `user` or `assistant` (not any
    string that happens to serialize), at least one message is required, a
    block is one of the three kinds that survive the trip to the prompt, and a
    tool carries the `input_schema` its calls are checked against. The
    transcript itself is checked too: a `tool_result` has to answer a call
    that was made before it, and only once. Everything else is the contract's
    400 — an accepted request is a promise that nothing was quietly dropped.
    The places where the port is stricter than the Rust reference are listed
    in `docs/contract/BASELINE.md`.

    Unknown fields are still ignored: a client may send the sampling controls
    the contract lists under `serve.endpoint.request.ignored_fields` without
    being refused, because they do not change what the endpoint answers.
    """

    model_config = ConfigDict(extra="ignore", strict=True)

    model: str
    messages: Annotated[list[Message], Field(min_length=1)]
    stream: bool = False
    system: str | list[TextBlock] | None = None
    tools: list[Tool] | None = None

    @model_validator(mode="after")
    def _the_transcript_fits(self) -> MessagesRequest:
        """Refuse a transcript whose tool results do not answer real calls.

        The blocks are checked one by one; this is the check that needs the
        WHOLE history: which calls were made, in which order, and which of
        them have already been answered.
        """
        _transcript_fits(self.messages)
        return self


def invalid(error: ValidationError) -> str:
    """The most useful problem of a request body, in one line.

    A union reports every branch it tried, and the first is usually the least
    informative — `str` before the block list says "should be a string" for an
    unsupported image block. The specific failures are preferred instead: a
    discriminated union's tag mismatch names the type it could not carry, which
    is what the caller has to fix.
    """
    problems = error.errors()
    first = next(
        (p for p in problems if p["type"] not in ("string_type", "int_type", "dict_type")),
        problems[0],
    )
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


def prompt(
    request: MessagesRequest, *, tools: Mapping[str, tool_protocol.Advertised] | None = None
) -> str:
    """The prompt of a request: the tool protocol, the system text, the messages.

    The transcript keeps the roles: a request that alternates a user and an
    assistant message reaches the channel as distinct parts, so a reply of the
    assistant is never read as an instruction of the user.

    A request with tools carries the **tool protocol** — the catalog with the
    input schema of every tool and the rules of the call — not the names of
    the tools: the model cannot call a tool whose arguments it cannot see.

    `tools` is the COMPILED catalog (`tool_protocol.catalog`), the same object
    the reply is checked against. Building it once means the model is shown
    exactly the tools a call is validated with — a duplicate or unusable tool
    was refused before this ran, not silently dropped here.
    """
    parts: list[str] = []
    # Only the compiled catalog is advertised. A tool that was refused at the
    # boundary — duplicated, nameless, unusable schema — must not reach the
    # model, because a call to it could never be validated.
    if tools:
        parts.append(tool_protocol.system_prompt(list(tools.values()), task(request)))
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
            # A failed tool and a successful one must not read the same way: the
            # model has to be able to tell "the command printed nothing" from
            # "the command was refused", or its next step is a guess.
            label = "tool error" if block.is_error else "tool result"
            parts.append(f"[{label} for id={block.tool_use_id}]\n{tool_result_text(block.content)}")
    return "\n\n".join(part for part in parts if part)


def tool_result_text(content: str | list[TextBlock]) -> str:
    """The text of a tool result: a string, or the text of its blocks."""
    if isinstance(content, str):
        return content
    return "\n".join(block.text for block in content)
