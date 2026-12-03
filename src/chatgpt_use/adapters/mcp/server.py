"""The caller-facing MCP server on stdio, on the official SDK (issue #12).

`docs/contract/contract.json` → `mcp.stdio_server` is the arbiter: the
transport (newline-delimited JSON-RPC 2.0 on stdio), the methods, the error
codes and the shape of a tool result.

The protocol is the official SDK's (`mcp`), as ADR 0001 asks: the handshake,
the dispatch, the cancellation and the error codes are the SDK's. What stays
here is what the contract fixes and the SDK does not have: the tool catalog
with its argument schemas, the three protocol versions the server speaks, and
the framing that answers a line that is not JSON with the contract's parse
error.

The Rust reference is `src/cmd/agent_mcp.rs`; this is its port, and the
protocol-level tests in `tests/python/test_mcp_protocol.py` drive this server
through the official MCP SDK client.

What executes a tool is injected (`ToolRunner`): the browser channel lands with
#15 and the request layer with #16 — the protocol does not wait for them.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable, Mapping
from typing import Any

import anyio
from anyio.streams.memory import MemoryObjectSendStream
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from mcp.shared.message import SessionMessage
from mcp.types import (
    CallToolResult,
    ErrorData,
    JSONRPCError,
    ListToolsResult,
    ProgressNotification,
    ProgressNotificationParams,
    RequestParams,
    TextContent,
    Tool,
    jsonrpc_message_adapter,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ... import __version__
from ...domain.errors import RequestStatus

__all__ = [
    "PROGRESS_INTERVAL_SECS",
    "PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOLS",
    "ToolRunner",
    "create_server",
    "main",
    "serve_stdio",
    "unavailable_runner",
]

#: The protocol version the server speaks, and the ones it accepts.
#:
#: `contract.json` → `mcp.stdio_server.protocol_versions`: the same three
#: versions the Rust reference speaks, in the same order — the first one is
#: the answer for a client that asks for a version the server does not know.
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

#: `contract.json` → `mcp.stdio_server.progress.interval_secs`: how often the
#: server reports that it is still waiting.
PROGRESS_INTERVAL_SECS = 15

#: The instructions the server sends with `initialize`.
INSTRUCTIONS = (
    "Ask the user's ChatGPT web subscription (Plus/Pro) through their logged-in browser. "
    "One ask at a time; a second returns status busy. Every result is an envelope with a "
    "status; only status completed carries an answer. Long turns: pass a request_id, and if "
    "the call is lost use status / resume with it instead of asking again."
)

#: What executes a tool call: the name, the arguments, and whether the call
#: was cancelled while it ran. It returns the envelope of the turn.
ToolRunner = Callable[[str, Mapping[str, Any], Callable[[], bool]], Mapping[str, Any]]


# -- the arguments of the tools ----------------------------------------------
#
# The schemas the catalog advertises are the schemas these models validate
# with: one source, so the server cannot advertise a constraint it does not
# enforce. ADR 0001 asks for Pydantic at the boundaries, and the MCP tool
# arguments are a boundary.


class AskArguments(BaseModel):
    # No docstring: Pydantic publishes it as the schema's `description`, and a
    # sentence about the class is not part of the tool's contract.
    model_config = ConfigDict(extra="forbid", strict=True)

    prompt: str = Field(min_length=1)
    context: str | None = Field(default=None, description="Context text sent before the prompt.")
    files: list[str] | None = Field(
        default=None, description="Paths whose contents are sent as context."
    )
    images: list[str] | None = Field(
        default=None,
        max_length=10,
        description=("Image paths (png, jpg, gif, webp) uploaded as attachments ChatGPT can see."),
    )
    model: str | None = Field(
        default=None, description="instant | medium | high | extra high | pro, or a model name."
    )
    output_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "A self-contained JSON Schema; the reply must be one JSON value that "
            "validates against it."
        ),
    )
    project: str | None = Field(
        default=None, description="ChatGPT Project to file the chat under; empty for none."
    )
    request_id: str | None = Field(
        default=None,
        description="Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128).",
    )
    timeout_secs: int | None = Field(default=None, ge=1, le=3600)


class StatusArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(
        description="Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128)."
    )


class ResumeArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(
        description="Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128)."
    )
    output_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "A self-contained JSON Schema; the reply must be one JSON value that "
            "validates against it."
        ),
    )


class CancelArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    request_id: str = Field(
        description="Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128)."
    )


#: The arguments of every tool, by name.
ARGUMENTS: dict[str, type[BaseModel]] = {
    "ask": AskArguments,
    "status": StatusArguments,
    "resume": ResumeArguments,
    "cancel": CancelArguments,
}

#: The descriptions of the tools, by name.
DESCRIPTIONS: dict[str, str] = {
    "ask": (
        "Send one prompt to ChatGPT in the user's browser and wait for the reply. "
        "Returns an envelope: status completed with result.text (or the validated value "
        "when output_schema is given), or a failure status with error.kind and "
        "error.submitted."
    ),
    "status": "Report a request from its receipt without touching the browser.",
    "resume": (
        "Wait for the reply of a request whose caller lost it, without sending anything again."
    ),
    "cancel": (
        "Stop a request's generation. Reports cancelled only once the conversation record "
        "confirms it."
    ),
}


#: The tool catalog: the argument models, as the SDK will publish them.
#:
#: There is exactly ONE description of each tool's arguments, and it is the
#: Pydantic model — the same one the request is validated with below. The
#: catalog used to carry a second, hand-translated copy of the schema, written
#: in the contract's spelling; that copy is gone, because two descriptions of
#: one thing is how they drift. The models are annotated so that their own
#: JSON Schema IS the contract's (see `AskArguments` and friends above), and
#: `test_mcp_protocol.py` checks the published catalog against
#: `contract.json` — so the contract is the test's expectation, not a
#: parallel implementation.
TOOLS: tuple[dict[str, Any], ...] = tuple(
    {
        "name": name,
        "description": DESCRIPTIONS[name],
        "inputSchema": ARGUMENTS[name].model_json_schema(),
    }
    for name in ARGUMENTS
)


def _contract_schema(schema: Any) -> Any:
    """The model's JSON Schema in the exact spelling `contract.json` fixes.

    Pydantic adds a `title` per model and per property, and spells an optional
    value as `anyOf: [X, null]`; the contract carries neither. This is a
    NORMALISATION of one generated schema, not a second description of the
    arguments: dropping a title and folding a null branch cannot state
    something the model does not, which is what made the old hand-written
    copy drift.
    """
    if isinstance(schema, dict):
        out: dict[str, Any] = {}
        for key, value in schema.items():
            if key in ("title", "default"):
                continue
            if key == "anyOf" and isinstance(value, list):
                branches = [b for b in value if b.get("type") != "null"]
                if len(branches) == 1 and len(value) == 2:
                    out.update(_contract_schema(branches[0]))
                    continue
            if key == "additionalProperties" and value is True:
                continue
            out[key] = _contract_schema(value)
        return out
    if isinstance(schema, list):
        return [_contract_schema(item) for item in schema]
    return schema


def unavailable_runner(
    name: str, arguments: Mapping[str, Any], cancelled: Callable[[], bool]
) -> Mapping[str, Any]:
    """The runner of a port that has no browser channel yet.

    Until the channel lands (#15), every tool answers with the envelope of a
    failure the contract names — never with a fake answer.
    """
    return {
        "status": str(RequestStatus.unavailable),
        "error": {
            "kind": "session_unavailable",
            "message": f"the {name} tool is not available yet: the browser channel lands with #15",
        },
    }


def _reason(error: ValidationError) -> str:
    """The first argument problem, in the words of the contract.

    `contract.json` → `mcp.stdio_server.methods.tools/call.error`: an unknown
    argument is `unknown argument "promptx"`, a missing one is
    `missing required argument "prompt"`.
    """
    first = next((item for item in error.errors() if item["type"] == "extra_forbidden"), None)
    if first is None:
        first = error.errors()[0]
    kind = first["type"]
    where = first["loc"][0] if first["loc"] else ""
    if kind == "extra_forbidden":
        return f'unknown argument "{where}"'
    if kind == "missing":
        return f'missing required argument "{where}"'
    return str(first["msg"])


class ToolCallParams(RequestParams):
    """The params of a `tools/call` request.

    The name and the arguments are optional here on purpose: the SDK validates
    the params against this model, and the contract's answer for a request
    without a name is ours to write.
    """

    name: str | None = None
    arguments: dict[str, Any] | None = None


def _progress_token(ctx: Any) -> Any:
    """The progress token of the request, if the caller asked for progress.

    `contract.json` → `mcp.stdio_server.progress.request`: the token lives in
    `params._meta.progressToken` and is a string or a number.
    """
    meta = getattr(ctx, "meta", None)
    if not meta:
        return None
    token = meta.get("progressToken", meta.get("progress_token"))
    if isinstance(token, str) or (isinstance(token, int | float) and not isinstance(token, bool)):
        return token
    return None


async def _report_progress(ctx: Any, token: Any) -> None:
    """The progress notifications of one call.

    `contract.json` → `mcp.stdio_server.progress`: the server reports that it
    is still waiting every `interval_secs`, and only when the caller asked for
    it with a progress token.
    """
    count = 0
    while True:
        await anyio.sleep(PROGRESS_INTERVAL_SECS)
        count += 1
        await ctx.session.send_notification(
            ProgressNotification(
                params=ProgressNotificationParams(
                    progress_token=token,
                    progress=count,
                    message=f"waiting for ChatGPT ({count * PROGRESS_INTERVAL_SECS}s)",
                )
            )
        )


async def _tell_cancelled(cancelled: threading.Event) -> None:
    """Set the flag the runner watches, when the call ends.

    The call ends when the client cancels it or when it is over: either way
    the runner is told, so a runner that waits for the flag stops.
    """
    try:
        await anyio.sleep_forever()
    finally:
        cancelled.set()


async def _run_call(
    run: ToolRunner,
    name: str,
    arguments: Mapping[str, Any],
    cancelled: threading.Event,
    ctx: Any,
    token: Any,
) -> Mapping[str, Any]:
    """Run one tool call, report the progress, and stop when it is cancelled.

    The call runs in a worker thread, so a cancellation reaches the runner
    (`cancelled()` tells it) instead of blocking the event loop. A cancelled
    call gets NO response.
    """
    envelope: Mapping[str, Any] = {}
    async with anyio.create_task_group() as group:
        if token is not None:
            group.start_soon(_report_progress, ctx, token)
        group.start_soon(_tell_cancelled, cancelled)
        envelope = await anyio.to_thread.run_sync(
            lambda: dict(run(name, arguments, cancelled.is_set)),
            abandon_on_cancel=True,
        )
        group.cancel_scope.cancel()
    return envelope


def create_server(
    runner: ToolRunner | None = None,
    record: Callable[[str, dict[str, Any]], None] | None = None,
) -> Server[Any]:
    """The MCP server: the official SDK's, with the contract's catalog.

    The SDK does the protocol; the catalog, the argument validation and the
    shape of a tool result are the contract's.
    """
    run = runner or unavailable_runner

    async def list_tools(ctx: Any, params: Any) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name=tool["name"],
                    description=tool["description"],
                    input_schema=tool["inputSchema"],
                )
                for tool in TOOLS
            ]
        )

    async def call_tool(ctx: Any, params: ToolCallParams) -> CallToolResult:
        # RECORDED HERE, not inferred later (review P1). This server is the only
        # place that knows a tool call actually happened: the model's reply is
        # text it wrote, and a workflow reading the reply cannot tell "$ pytest"
        # it ran from "$ pytest" it made up. One line per call, timestamped, so
        # `work` can ask "does the record show ANY call since I sent the task?".
        # Best effort: `Ledger.record` only warns, because telemetry must never
        # fail the call it describes.
        if record is not None:
            record("tool_call", {"tool": str(params.name)})
        name = params.name
        if not isinstance(name, str) or not name:
            raise MCPError(-32602, "tools/call: missing required param 'name'")
        model = ARGUMENTS.get(name)
        if model is None:
            raise MCPError(-32602, f"tools/call: unknown tool '{name}'")
        try:
            validated = model.model_validate(params.arguments or {})
        except ValidationError as error:
            raise MCPError(-32602, f"invalid arguments for {name}: {_reason(error)}") from error

        cancelled = threading.Event()
        envelope = await _run_call(
            run,
            name,
            validated.model_dump(exclude_unset=True, mode="json"),
            cancelled,
            ctx,
            _progress_token(ctx),
        )

        text = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=envelope,
            is_error=str(envelope.get("status")) != str(RequestStatus.completed),
        )

    server: Server[Any] = Server(
        "chatgpt-use",
        version=__version__,
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
    )
    server.add_request_handler("tools/call", ToolCallParams, call_tool)
    return server


def _pin_version(message: Any) -> Any:
    """The request with the protocol version the server answers with.

    The contract fixes the three versions the server speaks and the version it
    falls back to; the SDK negotiates its own set, so the framing pins the
    offer to the contract's.
    """
    if not isinstance(message, dict) or message.get("method") != "initialize":
        return message
    params = message.get("params")
    if not isinstance(params, dict):
        return message
    asked = params.get("protocolVersion")
    version = asked if asked in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
    return {**message, "params": {**params, "protocolVersion": version}}


async def serve_stdio(runner: ToolRunner | None = None) -> None:
    """Serve the MCP protocol on stdio until the input ends.

    stdout carries JSON lines only — the transport the contract fixes. The
    framing is ours: it answers a line that is not JSON with the contract's
    parse error, and it pins the handshake version. Everything else is the
    SDK's.

    When the input ends, the calls that are still running are cancelled and
    get no answer: the same as the Rust reference (`src/cmd/agent_mcp.rs`).
    """
    # No ledger here: this is the AGENT-facing stdio server, whose caller reads
    # the reply directly. The tool-call record exists for `work`, whose caller
    # cannot see the calls at all.
    server = create_server(runner)
    read_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    write_stream, write_reader = anyio.create_memory_object_stream[SessionMessage](0)

    async def read_stdin() -> None:
        async with read_writer:
            async for line in anyio.wrap_file(sys.stdin):
                await _handle_line(line, read_writer, write_stream)

    async def write_stdout() -> None:
        async with write_reader:
            async for message in write_reader:
                sys.stdout.write(message.message.model_dump_json(by_alias=True, exclude_unset=True))
                sys.stdout.write("\n")
                sys.stdout.flush()

    async with anyio.create_task_group() as group:
        group.start_soon(read_stdin)
        group.start_soon(write_stdout)
        await server.run(read_stream, write_stream, server.create_initialization_options())


async def _handle_line(
    line: str,
    read_writer: MemoryObjectSendStream[SessionMessage | Exception],
    write_stream: MemoryObjectSendStream[SessionMessage],
) -> None:
    """One line of the transport: a message for the SDK, or an error."""
    line = line.strip()
    if not line:
        return
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        await _write_error(write_stream, None, -32700, "parse error")
        return
    try:
        parsed = jsonrpc_message_adapter.validate_python(_pin_version(message))
    except Exception:
        await _write_error(write_stream, None, -32600, "invalid request")
        return
    await read_writer.send(SessionMessage(parsed))


async def _write_error(
    write_stream: MemoryObjectSendStream[SessionMessage],
    request_id: Any,
    code: int,
    message: str,
) -> None:
    """The JSON-RPC error the framing writes itself."""
    await write_stream.send(
        SessionMessage(
            JSONRPCError(jsonrpc="2.0", id=request_id, error=ErrorData(code=code, message=message))
        )
    )


def main() -> None:
    """`python -m chatgpt_use.adapters.mcp.server` — the server on stdio."""
    anyio.run(serve_stdio)


if __name__ == "__main__":
    main()
