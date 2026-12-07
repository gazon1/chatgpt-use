"""The FastMCP-native implementation of both MCP servers (issue #64).

The first prototype of this issue (`prototype.py`) kept the frozen contract's
shape and wrapped it in FastMCP's classes: a `Tool` subclass with an
overridden `to_mcp_tool`, a middleware for the error format, a hand-written
progress loop, a hand-written concurrency limiter and an HTTP stack. This one
starts from the other end: FastMCP's public API, and the question of how much
of OUR code survives it.

The product's invariants are what the answer has to keep, and they are not
the contract's wire:

- `agent-mcp` exposes only `ask`, `status`, `resume` and `cancel`;
- the remote server exposes only the local catalog its profile allows;
- one ChatGPT operation runs at a time;
- a cancellation reaches the OWNER of the operation, not just the thread
  that waits for it;
- an ambiguous send is never retried;
- the HTTP body limit and the call cap hold;
- authentication and the permission policy hold.

What is NOT ours: the protocol, the framing, the handshake, the tool
registration, the validation of the arguments, the progress notifications,
the transport and (for a static bearer) the authentication.
"""

from __future__ import annotations

import inspect
import json
import os
import threading
from collections.abc import Callable, Mapping
from typing import Annotated, Any
from urllib.parse import parse_qs

import anyio
from fastmcp import Context, FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.tools import ToolResult
from mcp.types import TextContent
from pydantic import BaseModel, Field
from pydantic_core import PydanticUndefined
from starlette.types import ASGIApp, Receive, Scope, Send

from chatgpt_use import __version__
from chatgpt_use.adapters.mcp.remote import MAX_BODY_BYTES, MAX_CONCURRENT_TOOL_CALLS
from chatgpt_use.adapters.mcp.server import (
    ARGUMENTS,
    DESCRIPTIONS,
    INSTRUCTIONS,
    PROGRESS_INTERVAL_SECS,
    ToolRunner,
)

__all__ = [
    "build_http_app",
    "build_stdio_server",
    "tool_from_model",
]


# -- the one adapter this design needs --------------------------------------


def _field_annotation(field: Any) -> Any:
    """The model's field as the annotation a tool signature carries.

    The model is the ONE description of a tool's arguments. FastMCP builds a
    tool's schema and validates its arguments against the tool's SIGNATURE, so
    the signature is built from the model's fields: the constraints and the
    descriptions travel in the annotation, because that is where a JSON
    schema generator looks for them. Nothing here describes the arguments a
    second time — it MOVES what the model already says.
    """
    extras: list[Any] = list(field.metadata)
    if field.description:
        extras.append(Field(description=field.description))
    return Annotated[tuple([field.annotation, *extras])] if extras else field.annotation


def tool_from_model(
    name: str,
    description: str,
    model: type[BaseModel],
    call: Callable[[Context, BaseModel], Any],
) -> Any:
    """A FastMCP tool whose arguments are the fields of `model`.

    `call` receives the context and the VALIDATED model. FastMCP validates
    the arguments against the signature; the model validates them again, in
    its own strictness, because the runner is the one that gets them and the
    runner must not see a value the model would refuse.
    """
    fields = model.model_fields
    parameters = [
        inspect.Parameter("ctx", inspect.Parameter.KEYWORD_ONLY, annotation=Context),
        *(
            inspect.Parameter(
                field_name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=_field_annotation(field),
                default=(
                    inspect.Parameter.empty if field.default is PydanticUndefined else field.default
                ),
            )
            for field_name, field in fields.items()
        ),
    ]

    async def run_tool(ctx: Context, **kwargs: Any) -> Any:
        return await call(ctx, model.model_validate(kwargs))

    run_tool.__signature__ = inspect.Signature(parameters)  # type: ignore[attr-defined]
    run_tool.__annotations__ = {  # type: ignore[attr-defined]
        "ctx": Context,
        "return": ToolResult,
        **{field_name: _field_annotation(field) for field_name, field in fields.items()},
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
        is_error=str(envelope.get("status")) != "completed",
    )


# -- the caller-facing server on stdio ---------------------------------------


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
    flag is the only way the work stops. That is the same contract the
    SDK-based server has, and the same one the runner already honours.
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
    runner: ToolRunner,
    *,
    progress_interval: float = PROGRESS_INTERVAL_SECS,
) -> FastMCP:
    """The caller-facing server: `ask`, `status`, `resume` and `cancel`.

    The catalog is the four tools and nothing else: the server exposes no
    local tool, whatever the profile says, because the caller-facing server
    and the local-tool server are two different servers.
    """
    server = FastMCP("chatgpt-use", version=__version__, instructions=INSTRUCTIONS)

    for name, model in ARGUMENTS.items():

        async def call(ctx: Context, arguments: BaseModel, *, _name: str = name) -> ToolResult:
            return await _run_call(
                runner,
                _name,
                arguments.model_dump(exclude_unset=True, mode="json"),
                ctx,
                progress_interval,
            )

        server.add_tool(tool_from_model(name, DESCRIPTIONS[name], model, call))
    return server


# -- the remote server, over Streamable HTTP --------------------------------


class _LocalTool:
    """One of the local project tools, as a FastMCP tool.

    The local catalog is a JSON schema, not a Pydantic model: the executor
    validates the arguments with `jsonschema` against exactly that schema,
    and the schema is what the catalog advertises. The signature is built
    from the schema, so FastMCP publishes what the catalog says and the
    executor enforces it.
    """

    def __init__(self, spec: Any, executor: Any, limiter: anyio.CapacityLimiter) -> None:
        self._spec = spec
        self._executor = executor
        self._limiter = limiter
        self._required = set(spec.input_schema.get("required", []))

    async def run(self, arguments: Mapping[str, Any]) -> ToolResult:
        # An optional argument the caller did not send arrives as the
        # signature's default (None). The catalog's schema says what an
        # optional argument is, and None is not it, so the absent ones are
        # dropped here rather than handed to the executor as an explicit
        # null the schema would refuse.
        sent = {
            name: value
            for name, value in arguments.items()
            if value is not None or name in self._required
        }
        outcome = await anyio.to_thread.run_sync(
            lambda: self._executor.execute(self._spec.name, sent),
            limiter=self._limiter,
        )
        return ToolResult(
            content=[TextContent(type="text", text=outcome.content)],
            is_error=not outcome.ok,
        )


def _schema_annotation(schema: Mapping[str, Any]) -> Any:
    """A JSON schema property as the annotation a tool signature carries."""
    kind = schema.get("type")
    annotation: Any = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list[str],
        "object": dict[str, Any],
    }.get(kind, Any)
    extras: list[Any] = []
    if schema.get("description"):
        extras.append(Field(description=schema["description"]))
    if schema.get("maxLength") is not None and kind == "string":
        extras.append(Field(max_length=schema["maxLength"]))
    if schema.get("minimum") is not None and kind in ("integer", "number"):
        extras.append(Field(ge=schema["minimum"]))
    if schema.get("maximum") is not None and kind in ("integer", "number"):
        extras.append(Field(le=schema["maximum"]))
    return Annotated[tuple([annotation, *extras])] if extras else annotation


def local_tool_from_spec(spec: Any, executor: Any, limiter: anyio.CapacityLimiter) -> Any:
    """A FastMCP tool for one of the local project tools."""
    schema = spec.input_schema
    properties: Mapping[str, Any] = schema.get("properties", {})
    required = set(schema.get("required", []))
    parameters = [
        inspect.Parameter(
            name,
            inspect.Parameter.KEYWORD_ONLY,
            annotation=_schema_annotation(prop),
            default=(inspect.Parameter.empty if name in required else None),
        )
        for name, prop in properties.items()
    ]
    tool = _LocalTool(spec, executor, limiter)

    async def run_tool(**kwargs: Any) -> ToolResult:
        return await tool.run(kwargs)

    run_tool.__signature__ = inspect.Signature(parameters)  # type: ignore[attr-defined]
    run_tool.__annotations__ = {  # type: ignore[attr-defined]
        "return": ToolResult,
        **{name: _schema_annotation(prop) for name, prop in properties.items()},
    }
    run_tool.__name__ = spec.name
    run_tool.__doc__ = spec.description
    return run_tool


def build_http_app(
    catalog: Any,
    *,
    token: str | None = None,
    query_token: bool = True,
    max_concurrent: int = MAX_CONCURRENT_TOOL_CALLS,
    body_limit: int = MAX_BODY_BYTES,
) -> tuple[Any, Any]:
    """The remote server: the local catalog over Streamable HTTP.

    Returns the app and the FastMCP app behind it: the app is what a client
    talks to, and the second one carries the lifespan that has to be run for
    the session manager to work.
    """
    auth = None
    if token is not None:
        # FastMCP's own static bearer: the token is a token, and the 401 is
        # the framework's. The project's own gate is not needed for this.
        auth = StaticTokenVerifier({token: {"client_id": "chatgpt-use", "scopes": []}})
    server = FastMCP("chatgpt-use", version=__version__, instructions=INSTRUCTIONS, auth=auth)
    limiter = anyio.CapacityLimiter(max_concurrent)
    for spec in catalog.specs:
        server.add_tool(local_tool_from_spec(spec, catalog.executor, limiter))
    fastmcp_app = server.http_app(
        path="/mcp",
        json_response=True,
        stateless_http=True,
        max_request_body_size=body_limit,
    )
    app: Any = fastmcp_app
    if token is not None and query_token:
        # The query form stays: a connector that cannot send a header can
        # only put the token in the query string. The framework's gate reads
        # the header, so the query form is turned into the header HERE, in
        # front of the framework's app.
        app = QueryToken(app, token)
    return app, fastmcp_app


class QueryToken:
    """The `?token=` form, as a wrapper around the framework's gate.

    The framework's gate reads the `Authorization` header. A client that
    can only put the token in the query string is answered by turning it into
    that header here — in front of the framework's app, so the gate sees a
    bearer and not a query string.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http" and scope.get("method") == "POST":
            query = parse_qs(scope.get("query_string", b"").decode())
            if query.get("token", [""])[0] == self.token:
                headers = [
                    (key, value)
                    for key, value in scope.get("headers", [])
                    if key != b"authorization"
                ]
                headers.append((b"authorization", f"Bearer {self.token}".encode()))
                scope = {**scope, "headers": headers}
        await self.app(scope, receive, send)


def _demo_runner(
    name: str, arguments: Mapping[str, Any], cancelled: Callable[[], bool]
) -> Mapping[str, Any]:
    """The runner of the spike's stdio server.

    `CHATGPT_USE_SPIKE_TOOL=slow` makes the call wait — and wait for the
    cancellation — so the cancellation and the progress can be measured.
    """
    if os.environ.get("CHATGPT_USE_SPIKE_TOOL") == "slow":
        while not cancelled():
            threading.Event().wait(0.05)
    return {"status": "completed", "result": {"text": f"{name} answered"}}


def main() -> None:
    """`python native.py` — the spike's stdio server."""
    interval = float(os.environ.get("CHATGPT_USE_SPIKE_PROGRESS_SECS", PROGRESS_INTERVAL_SECS))
    anyio.run(
        lambda: build_stdio_server(_demo_runner, progress_interval=interval).run_stdio_async(
            show_banner=False
        )
    )


if __name__ == "__main__":
    main()
