"""The FastMCP prototype for issue #64: the same contract, through FastMCP.

This is the spike, not the product: it exists to measure whether PrefectHQ
`fastmcp` can serve the frozen contract of `docs/contract/contract.json`
without giving up the wire the contract fixes.

The prototype keeps the *project's* own pieces — the Pydantic argument models,
the argument reasons, the tool catalog, the token gate and the body limit — and
puts them behind FastMCP's public API (`fastmcp.FastMCP`, `fastmcp.tools.Tool`,
`fastmcp.server.middleware.Middleware`). Whatever FastMCP cannot do is what
the spike measures; the measurements are in `spikes/fastmcp/test_spike.py` and
the decision is in `docs/adr/0002-fastmcp-spike.md`.

Nothing here is a runtime dependency of the package: `fastmcp` lives in this
directory's own venv (`mise run spike-fastmcp`).
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import anyio
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError
from fastmcp.server.dependencies import get_context
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent
from mcp.types import Tool as MCPTool
from pydantic import BaseModel, PrivateAttr, ValidationError
from starlette.types import ASGIApp

from chatgpt_use import __version__
from chatgpt_use.adapters.mcp.remote import (
    MAX_BODY_BYTES,
    MAX_CONCURRENT_TOOL_CALLS,
    BearerVerifier,
    BodyLimit,
    PathAlias,
    TokenGate,
    ToolCatalog,
)
from chatgpt_use.adapters.mcp.server import (
    ARGUMENTS,
    DESCRIPTIONS,
    INSTRUCTIONS,
    PROGRESS_INTERVAL_SECS,
    TOOLS,
    _reason,
)
from chatgpt_use.domain.packets import ToolSpec

#: What executes a tool call — the same signature the stdio server uses.
ToolRunner = Callable[[str, Mapping[str, Any], Callable[[], bool]], Mapping[str, Any]]


def _envelope_result(envelope: Mapping[str, Any]) -> ToolResult:
    """The contract's tool result: the envelope as text AND as structured content.

    `contract.json` → `mcp.stdio_server.methods.tools/call.result`: the text is
    the compact JSON of the envelope and `structuredContent` is the envelope.
    """
    text = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=dict(envelope),
        is_error=str(envelope.get("status")) != "completed",
    )


class ContractTool(Tool):
    """A tool that answers the contract, not FastMCP's defaults.

    FastMCP validates the arguments against the *function's* signature and
    answers a bad call with a tool-level `isError` result. The contract wants
    a JSON-RPC `-32602` with a message of its own, so the tool validates with
    the project's Pydantic model and lets the middleware shape the error.
    """

    _model: type[BaseModel] = PrivateAttr()
    _runner: ToolRunner = PrivateAttr()
    _progress_interval: float = PrivateAttr(default=PROGRESS_INTERVAL_SECS)

    def to_mcp_tool(self, **overrides: Any) -> MCPTool:
        """The catalog entry: exactly the contract's three fields.

        FastMCP adds a `title` and an `outputSchema`; the contract's entry has
        a name, a description and an input schema, and nothing else.
        """
        return MCPTool(
            name=overrides.get("name", self.name),
            description=overrides.get("description", self.description),
            input_schema=overrides.get("inputSchema", self.parameters),
        )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Validate the arguments the contract's way, then run the tool."""
        validated = self._model.model_validate(arguments or {})
        cancelled = threading.Event()
        envelope = await self._call(
            validated.model_dump(exclude_unset=True, mode="json"), cancelled
        )
        return _envelope_result(envelope)

    async def _call(
        self, arguments: dict[str, Any], cancelled: threading.Event
    ) -> Mapping[str, Any]:
        """Run the tool in a thread, report the progress, stop when cancelled.

        The same shape as the project's stdio server: the call runs in a worker
        thread, so a cancellation reaches the runner (`cancelled()` tells it)
        instead of blocking the event loop, and a cancelled call gets NO
        response.
        """
        envelope: Mapping[str, Any] = {}
        async with anyio.create_task_group() as group:
            token = _progress_token()
            if token is not None:
                group.start_soon(_report_progress, token, self._progress_interval)
            envelope = await anyio.to_thread.run_sync(
                lambda: dict(self._runner(self.name, arguments, cancelled.is_set)),
                abandon_on_cancel=True,
            )
            group.cancel_scope.cancel()
        return envelope


def _progress_token() -> Any:
    """The progress token of the request, if the caller asked for progress.

    `contract.json` → `mcp.stdio_server.progress.request`: the token lives in
    `params._meta.progressToken` and is a string or a number.
    """
    try:
        context = get_context()
    except Exception:  # pragma: no cover - outside a request
        return None
    request = getattr(context, "request_context", None)
    meta = getattr(request, "meta", None) or {}
    token = meta.get("progressToken", meta.get("progress_token"))
    if isinstance(token, str) or (isinstance(token, int | float) and not isinstance(token, bool)):
        return token
    return None


async def _report_progress(token: Any, interval: float) -> None:
    """The progress notifications of one call.

    `contract.json` → `mcp.stdio_server.progress`: the server reports that it is
    still waiting every `interval_secs`, and only when the caller asked for it
    with a progress token.
    """
    context = get_context()
    count = 0
    while True:
        await anyio.sleep(interval)
        count += 1
        await context.report_progress(
            progress=count,
            message=f"waiting for ChatGPT ({count * interval}s)",
        )


class ContractMiddleware(Middleware):
    """The contract's protocol errors, raised where FastMCP lets them be.

    A bad call is a protocol error (`-32602`), not a tool result: FastMCP
    answers an exception raised inside a tool with `isError`, so the error has
    to be raised here, in the middleware, where it reaches the wire as a
    JSON-RPC error.
    """

    async def on_call_tool(self, context: MiddlewareContext, call_next: Any) -> Any:
        name = getattr(context.message, "name", "")
        try:
            return await call_next(context)
        except ValidationError as error:
            raise MCPError(-32602, f"invalid arguments for {name}: {_reason(error)}") from error
        except NotFoundError as error:
            raise MCPError(-32602, f"tools/call: unknown tool '{name}'") from error


def build_stdio_server(
    runner: ToolRunner, *, progress_interval: float = PROGRESS_INTERVAL_SECS
) -> FastMCP:
    """The stdio server, through FastMCP: the contract's four tools.

    `agent-mcp` exposes `ask/status/resume/cancel` and nothing else — the
    remote local-tool catalog is a different server on purpose.
    """
    server = FastMCP("chatgpt-use", version=__version__, instructions=INSTRUCTIONS)
    server.add_middleware(ContractMiddleware())
    for tool in TOOLS:
        registered = ContractTool(
            name=tool["name"],
            description=DESCRIPTIONS[tool["name"]],
            parameters=tool["inputSchema"],
        )
        registered._model = ARGUMENTS[tool["name"]]
        registered._runner = runner
        registered._progress_interval = progress_interval
        server.add_tool(registered)
    return server


class LocalTool(Tool):
    """One of the local project tools, through FastMCP."""

    _spec: ToolSpec = PrivateAttr()
    _catalog: ToolCatalog = PrivateAttr()
    _limiter: anyio.CapacityLimiter = PrivateAttr()

    def to_mcp_tool(self, **overrides: Any) -> MCPTool:
        return MCPTool(
            name=self._spec.name,
            description=self._spec.description,
            input_schema=self._spec.input_schema,
        )

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        """Run the tool behind the same cap the SDK-based server has."""
        outcome = await anyio.to_thread.run_sync(
            lambda: self._catalog.executor.execute(self._spec.name, dict(arguments or {})),
            limiter=self._limiter,
        )
        return ToolResult(
            content=[TextContent(type="text", text=outcome.content)],
            is_error=not outcome.ok,
        )


@dataclass
class HttpStack:
    """The FastMCP HTTP app behind the project's middleware.

    `lifespan()` enters the FastMCP app's own lifespan: its session manager
    needs the task group that lifespan starts, and the plain ASGI middleware
    around it does not forward the lifespan scope — so an adoption has to
    carry the lifespan explicitly.
    """

    app: ASGIApp
    starlette: Any

    def lifespan(self) -> Any:
        """The FastMCP app's lifespan, as an async context manager."""
        return self.starlette.router.lifespan_context(self.starlette)


def build_http_app(
    catalog: ToolCatalog,
    *,
    token: str | None = None,
    max_concurrent: int = MAX_CONCURRENT_TOOL_CALLS,
) -> HttpStack:
    """The remote server, through FastMCP: the local tools over Streamable HTTP.

    The transport is FastMCP's HTTP app; the policy around it — the token
    gate, the body limit, the path alias, the cap on the calls in flight — is
    the project's, exactly as the SDK-based server does it.
    """
    server = FastMCP("chatgpt-use", version=__version__, instructions=INSTRUCTIONS)
    limiter = anyio.CapacityLimiter(max_concurrent)
    for spec in catalog.specs:
        registered = LocalTool(
            name=spec.name,
            description=spec.description,
            parameters=spec.input_schema,
        )
        registered._spec = spec
        registered._catalog = catalog
        registered._limiter = limiter
        server.add_tool(registered)
    starlette = server.http_app(
        path="/",
        json_response=True,
        stateless_http=True,
        max_request_body_size=MAX_BODY_BYTES,
    )
    app: ASGIApp = starlette
    app = BodyLimit(app)
    if token is not None:
        app = TokenGate(app, BearerVerifier(token))
    return HttpStack(app=PathAlias(app), starlette=starlette)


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
    """`python prototype.py` — the spike's stdio server."""
    interval = float(os.environ.get("CHATGPT_USE_SPIKE_PROGRESS_SECS", PROGRESS_INTERVAL_SECS))
    anyio.run(
        lambda: build_stdio_server(_demo_runner, progress_interval=interval).run_stdio_async(
            show_banner=False
        )
    )


if __name__ == "__main__":
    main()
