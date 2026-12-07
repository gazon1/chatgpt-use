"""The caller-facing MCP server on stdio, on FastMCP (issue #91).

ADR 0002 adopted FastMCP for both MCP servers: the protocol, the transport,
the handshake, the tool registration, the validation of the arguments and the
progress notifications are the framework's. What stays here is the product's
own: the four tools and the models that describe their arguments, the runner
that owns the browser operation, and the envelope as the answer.

The models are the ONE description of the arguments — FastMCP builds the
published schema from the tool's SIGNATURE, and the signature is built from
the models, so the schema the caller reads is the schema the runner is
validated with. The contract (`docs/contract/contract.json` →
`mcp.stdio_server`) is the expectation the suite checks the server against.

Nothing here talks to chatgpt.com: the runner is injected, and the tests
drive the server with runners of their own.
"""

from __future__ import annotations

import inspect
import json
import threading
from collections.abc import Callable, Mapping
from typing import Annotated, Any

import anyio
from fastmcp import Context, FastMCP
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from pydantic import BaseModel, ConfigDict, Field

from ... import __version__
from ...domain.errors import RequestStatus

__all__ = [
    "ARGUMENTS",
    "DESCRIPTIONS",
    "INSTRUCTIONS",
    "PROGRESS_INTERVAL_SECS",
    "ToolRunner",
    "build_stdio_server",
    "main",
    "serve_stdio",
    "tool_from_model",
    "unavailable_runner",
]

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


# -- the one adapter this design needs --------------------------------------


def _annotation(field: Any) -> Any:
    """The model's field as the annotation a tool's signature carries.

    FastMCP builds a tool's schema and validates its arguments against the
    tool's SIGNATURE, so the signature is built from the model's fields: the
    constraints, the strictness and the descriptions travel in the annotation,
    because that is where a JSON schema generator looks for them. Nothing here
    describes the arguments a second time — it MOVES what the model says.
    """
    extras: list[Any] = [*field.metadata, Field(strict=True)]
    if field.description:
        extras.append(Field(description=field.description))
    # `Annotated` is built at runtime: the metadata is not known statically,
    # so the type checker cannot read it as a type expression.
    return Annotated[tuple([field.annotation, *extras])]  # ty: ignore[invalid-type-form]


def tool_from_model(
    name: str,
    description: str,
    model: type[BaseModel],
    call: Callable[[Context, BaseModel], Any],
) -> Any:
    """A FastMCP tool whose arguments are the fields of `model`.

    `call` receives the context and the VALIDATED model. The model validates
    the arguments in its own strictness, because the runner is the one that
    gets them and the runner must not see a value the model would refuse.
    """
    fields = model.model_fields
    parameters = [
        inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context),
        *(
            inspect.Parameter(
                field_name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=_annotation(field),
                default=inspect.Parameter.empty if field.is_required() else field.default,
            )
            for field_name, field in fields.items()
        ),
    ]

    async def run_tool(ctx: Context, **kwargs: Any) -> Any:
        return await call(ctx, model.model_validate(kwargs))

    run_tool.__signature__ = inspect.Signature(parameters)  # ty: ignore[missing-attribute]
    run_tool.__annotations__ = {
        "ctx": Context,
        "return": ToolResult,
        **{field_name: _annotation(field) for field_name, field in fields.items()},
    }
    run_tool.__name__ = name
    run_tool.__doc__ = description
    return run_tool


def _envelope(envelope: Mapping[str, Any]) -> ToolResult:
    """The envelope as the tool's answer: the text AND the structured content."""
    return ToolResult(
        content=[
            TextContent(
                type="text",
                text=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            )
        ],
        structured_content=dict(envelope),
        is_error=str(envelope.get("status")) != str(RequestStatus.completed),
    )


async def _report_progress(ctx: Context, interval: float) -> None:
    """The progress notifications of one call, while it runs.

    FastMCP's own progress API: it sends a notification only when the caller
    asked for one with a progress token, so this code does not have to know
    whether progress was wanted.
    """
    count = 0
    while True:
        await anyio.sleep(interval)
        count += 1
        await ctx.report_progress(
            progress=count,
            message=f"waiting for ChatGPT ({count * int(interval)}s)",
        )


async def _run_call(
    runner: ToolRunner,
    name: str,
    arguments: Mapping[str, Any],
    ctx: Context,
    progress_interval: float,
) -> ToolResult:
    """Run one tool call: in a thread, with progress, and with cancellation.

    The runner is the browser channel: it blocks, and it polls `cancelled` to
    stop the operation it OWNS. A cancelled MCP request has to reach THAT and
    not merely stop the server waiting: the request's scope is cancelled, the
    `finally` sets the flag, and the runner's own subprocess dies with it.

    The thread is abandoned, not killed — a thread cannot be killed — so the
    flag is the only way the work stops.
    """
    cancelled = threading.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(_report_progress, ctx, progress_interval)
        try:
            envelope = await anyio.to_thread.run_sync(
                lambda: dict(runner(name, arguments, cancelled.is_set)),
                abandon_on_cancel=True,
            )
        finally:
            cancelled.set()
            group.cancel_scope.cancel()
    return _envelope(envelope)


def build_stdio_server(
    runner: ToolRunner | None = None,
    *,
    progress_interval: float = PROGRESS_INTERVAL_SECS,
) -> FastMCP:
    """The caller-facing server: `ask`, `status`, `resume` and `cancel`.

    The catalog is the four tools and nothing else: the server exposes no
    local tool, whatever the profile says, because the caller-facing server
    and the local-tool server are two different servers.
    """
    run = runner or unavailable_runner
    server = FastMCP("chatgpt-use", version=__version__, instructions=INSTRUCTIONS)

    for name, model in ARGUMENTS.items():

        async def call(ctx: Context, arguments: BaseModel, *, _name: str = name) -> ToolResult:
            return await _run_call(
                run,
                _name,
                arguments.model_dump(mode="json"),
                ctx,
                progress_interval,
            )

        server.add_tool(tool_from_model(name, DESCRIPTIONS[name], model, call))
    return server


async def serve_stdio(runner: ToolRunner | None = None) -> None:
    """Serve the MCP protocol on stdio until the input ends.

    stdout carries JSON lines only — the transport the contract fixes. The
    framing, the handshake and the protocol versions are the framework's.
    """
    await build_stdio_server(runner).run_stdio_async(show_banner=False)


def main() -> None:
    """`python -m chatgpt_use.adapters.mcp.server` — the server on stdio."""
    anyio.run(serve_stdio)


if __name__ == "__main__":
    main()
