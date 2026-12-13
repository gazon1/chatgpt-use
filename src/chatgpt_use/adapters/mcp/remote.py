"""The remote MCP server: local project tools for ChatGPT (issues #18, #91).

`docs/contract/contract.json` → `mcp.http_server` and → `tools` are the
arbiter: the tool catalog, the argument shapes, the result shape and the
authentication modes.

The server runs on FastMCP (ADR 0002): the protocol, the transport, the
tool registration, the validation of the arguments and the static bearer are
the framework's. What stays here is the product's own: the catalog (the tools
the profile allows), the executor, the read-only refusal, the registry of the
calls in flight, the limit on the bodies in flight, the read deadline, the
`?token=` form, the call cap, and the uvicorn composition with this
process's signal ownership.

The OAuth server (`oauth.py`) is untouched: it gets its own spike.

Nothing here talks to chatgpt.com.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import inspect
import json
import signal
import sys
import threading
import time
from collections.abc import Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, ClassVar, Protocol
from urllib.parse import parse_qs

import anyio
from fastmcp import FastMCP
from fastmcp.server.auth.middleware import RequireAuthMiddleware
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.server.middleware import Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
from mcp.types import TextContent
from pydantic import Field
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ...application.cleanup import Cleanup
from ...domain.enums import PermissionMode
from ...domain.packets import ToolResult as ExecutorResult
from ...domain.packets import ToolSpec
from .oauth import OAuthApp, OAuthServer, OAuthTokenVerifier

__all__ = [
    "MAX_BODY_BYTES",
    "MAX_CONCURRENT_TOOL_CALLS",
    "READ_ONLY_REFUSAL",
    "SHUTDOWN_REFUSAL",
    "ActiveCalls",
    "BodyLimit",
    "CallRegistryPort",
    "QueryToken",
    "StaticTokenGate",
    "TokenGate",
    "ToolCatalog",
    "ToolExecutorPort",
    "build_app",
    "build_server",
    "create_server",
    "run",
    "serve_http",
]

#: How big a `tools/call` body may be, in bytes.
#:
#: `contract.json` → `mcp.http_server.limits.max_body_bytes`. The schema's
#: `maxLength` bounds an argument *after* the JSON was parsed; this bounds the
#: parse itself, which is the part that costs memory before any validation can
#: refuse the call.
MAX_BODY_BYTES = 1_000_000

#: How many tool calls may run at once.
#:
#: `contract.json` → `mcp.http_server.limits.max_concurrent_tool_calls`. Each
#: call may be a `bash` command that runs for minutes, so an unqualified
#: server lets one client hold every thread in the pool. A call over the cap
#: waits for a slot rather than failing: the caller asked for real work.
MAX_CONCURRENT_TOOL_CALLS = 8

#: How many requests may hold a BODY at once.
#:
#: A different limit from the one above, and it has to exist separately: the
#: tool-call cap is applied inside the handler, which is reached only after
#: `BodyLimit` has already read and buffered the body. So N clients could each
#: hold up to `MAX_BODY_BYTES` of memory while waiting their turn, and the
#: "8 concurrent calls" number would say nothing about it.
#:
#: This is the ASGI-level limit, and the slot is taken BEFORE the body is read
#: and given back when the response is sent. A request that waits for a slot
#: has not read its body yet, so it holds no memory: a slot exists exactly
#: while its body is alive, and the number of bodies in the server is the
#: number of slots — not the number of requests that happen to be waiting.
#:
#: A request that cannot get a slot waits for one rather than being refused:
#: it asked for real work, and a short wait is better than an error it cannot
#: act on. The queue of waiting requests is bounded too — past twice this
#: number the request is refused with `429` and a JSON-RPC `-32000` body, so
#: the server answers instead of queueing without end. Eight is one per
#: tool-call slot, so a client whose request was accepted is never refused for
#: lack of a slot it will never get.
MAX_CONCURRENT_BODIES = 8

#: How long a shutdown waits for the tool threads to finish, in seconds.
#:
#: A call in flight runs a child process; the cancel flag stops it, and the
#: thread that started it comes back a moment later. This bounds that wait.
#: A thread that is still running after it has been given this long is left
#: alone — the child was already killed, so the worst case is a thread that
#: never returns, not an orphan process.
CALL_DRAIN_TIMEOUT = 10.0

#: How long uvicorn waits for in-flight responses before it stops waiting.
#:
#: Uvicorn's own default is no limit at all, which turns a client that keeps
#: a connection open into a shutdown that never finishes.
GRACEFUL_SHUTDOWN_TIMEOUT = 5

#: How long ONE request body may take to arrive, in seconds.
#:
#: The size and count limits bound how much a body costs; this bounds how long
#: it may hold a slot. A client that opens a POST and dribbles never finishes,
#: and the slot it holds is one another caller cannot have — the same wedge the
#: endpoint's own `BODY_READ_TIMEOUT` closes, for the same reason.
BODY_READ_TIMEOUT = 30.0

#: `contract.json` → `mcp.http_server.methods.tools/call.read_only_refusal`:
#: what a mutating tool answers under the read-only profile.
READ_ONLY_REFUSAL = (
    "tool '{name}' is disabled: this MCP server runs in the read-only profile "
    "(read_file/list_dir/grep only). Restart with --profile full on a trusted, "
    "non-exposed setup to enable write_file/bash."
)

#: The answer a call gets when the server is already stopping.
#:
#: The refusal is a TOOL error, not a protocol error: the request was well
#: formed, and the server is telling the client that it is going away.
SHUTDOWN_REFUSAL = "tools/call: the server is shutting down"

#: The path the MCP route is served on. ONE url: the alias that served the
#: same route twice is gone (ADR 0002).
MCP_PATH = "/mcp"


class _ServerStopping(Exception):
    """Raised in the tool thread when the shutdown beat the call.

    The call is REFUSED, not failed: nothing ran, so nothing has to be undone.
    """


class ToolExecutorPort(Protocol):
    """What runs a tool: the local tools, injected by the composition root.

    `cancelled()` is the CANCELLATION CONTRACT, and it is not optional. A remote
    call can run `bash` for minutes; when the client cancels, the server has to
    be able to say so to the thing that owns the child process. A thread cannot
    be killed from outside, so the executor polls this and kills its own process
    group — which is exactly what the local agent loop already does with
    `abandon_on_cancel` plus a `threading.Event`.
    """

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str = "",
        cancelled: threading.Event | None = None,
    ) -> ExecutorResult:
        """Run one tool. `cancelled` is set when the caller stops waiting."""
        ...

    def close(self) -> bool:
        """Stop everything the executor owns, and say whether anything is left.

        The executor owns the processes its tool calls started, so the server
        that holds it closes it on the way out - and the answer says whether
        a process is still running, which a shutdown has to report rather
        than assume.
        """
        ...


class CallRegistryPort(Protocol):
    """What the process lifecycle has to know about a call in flight.

    The protocol adapters may not import the infrastructure layer (the
    architecture map keeps them apart), so the composition root passes this
    port in and wires it to the lifecycle coordinator.
    """

    def register(self, task: asyncio.Task[Any] | None) -> None:
        """Say that `task` owns a child, so a signal reaches it."""
        ...

    def unregister(self, task: asyncio.Task[Any] | None) -> None:
        """Say that `task` is done with its child."""
        ...


class ActiveCalls:
    """The tool calls in flight, so a shutdown can stop them.

    A remote call can run `bash` for minutes, and the server can be asked to
    stop while it does. Stopping a call takes two things, and one of them
    alone is not enough:

    - the FLAG stops the CHILD: the shell, git and grep poll it and kill
      their process groups, so nothing is left running after the server is
      gone;
    - the TASK cancellation stops the WAITING: the client is answered, and
      the thread that runs the tool is abandoned.

    The registry is what a shutdown iterates over. A call removes ITSELF when
    the thread that ran it is done, because that is the moment the child was
    reaped — so a drain that waits for the registry to empty waits for the
    children, not for the requests.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: dict[int, tuple[threading.Event, asyncio.Task[Any] | None]] = {}
        self._next = 0
        self._stopping = False

    def add(self, cancelled: threading.Event, task: asyncio.Task[Any] | None) -> int | None:
        """Register a call that is RUNNING, and return the key that removes it.

        Called by the tool thread, before the tool starts: a call that is still
        waiting for a slot has no child yet, and a child nobody waits for is
        the thing this registry exists to prevent.

        `None` means the registry is STOPPING, and the call must not start at
        all. Setting the cancel flag was not enough: the flag is polled by the
        tools that poll it, and a file write does not poll anything, so a
        request that arrived while the shutdown ran could still change the
        project afterwards. A shutdown a request can overtake is not a
        shutdown.
        """
        with self._lock:
            if self._stopping:
                return None
            self._next += 1
            key = self._next
            self._calls[key] = (cancelled, task)
        return key

    def remove(self, key: int) -> None:
        """The call is over: its child is reaped."""
        with self._lock:
            self._calls.pop(key, None)

    def pending(self) -> int:
        """How many calls are in flight right now."""
        with self._lock:
            return len(self._calls)

    def cancel_all(self) -> None:
        """Stop every call in flight: set the flag, cancel the task.

        The registry is stopped for good: a call that arrives afterwards is
        REFUSED (see `add`), so a shutdown cannot be raced by a request that
        comes in while it runs.
        """
        with self._lock:
            self._stopping = True
            calls = list(self._calls.values())
        for cancelled, task in calls:
            cancelled.set()
            if task is not None:
                task.cancel()

    async def drain(self, timeout: float) -> bool:
        """Wait, bounded, for the calls to finish. True when they did.

        `shortcut:` a call whose thread never returns keeps the registry
        non-empty forever, and this gives up rather than hang. The child was
        already killed by the cancel flag, so what is left is a thread, not an
        orphan process.
        """
        deadline = time.monotonic() + timeout
        while True:
            if not self.pending():
                # A thread that has not registered yet would be a child
                # nobody waits for: one more beat to see it arrive.
                await asyncio.sleep(0.05)
                if not self.pending():
                    return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.02)


@dataclass(frozen=True, slots=True)
class ToolCatalog:
    """The tools this server exposes, and the executor behind them.

    Both are injected: the protocol adapters may not import `adapters.tools`
    (the architecture map keeps the two servers separate from the tools), so
    the composition root builds the executor and the specs and hands them here.
    """

    specs: tuple[ToolSpec, ...]
    executor: ToolExecutorPort
    read_only: bool
    #: NOTE: a per-call `record` hook was added here and then REMOVED (review
    #: R20). `work` needs evidence correlated with ONE request; a hook on this
    #: shared server cannot supply it. What it wrote was global to the server,
    #: so a concurrent client's call, or a call the executor rejected for bad
    #: arguments, looked like this task's work. The hook is gone rather than
    #: left as a plausible-looking switch that cannot answer the question.
    #: Every tool the full profile has, so the read-only refusal can tell
    #: "withheld by the profile" apart from "not a tool at all".
    all_tool_names: frozenset[str] = frozenset()


# -- the tools ---------------------------------------------------------------


def _annotation(schema: Mapping[str, Any]) -> Any:
    """A JSON schema property as the annotation a tool's signature carries."""
    kind = schema.get("type")
    annotation: Any = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
        "array": list[str],
        "object": dict[str, Any],
    }.get(kind, Any)
    extras: dict[str, Any] = {"strict": True}
    if schema.get("description"):
        extras["description"] = schema["description"]
    if kind == "string" and schema.get("maxLength") is not None:
        extras["max_length"] = schema["maxLength"]
    # `Annotated` is built at runtime: the metadata is not known statically,
    # so the type checker cannot read it as a type expression.
    return Annotated[tuple([annotation, Field(**extras)])]  # ty: ignore[invalid-type-form]


def _result(text: str, *, is_error: bool) -> ToolResult:
    """`contract.json` → `tools.mcp_result`: one text block and `isError`."""
    return ToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={"content": text, "isError": is_error},
        is_error=is_error,
    )


async def _execute(
    spec: ToolSpec,
    catalog: ToolCatalog,
    registry: ActiveCalls,
    limiter: anyio.CapacityLimiter,
    lifecycle: CallRegistryPort | None,
    arguments: Mapping[str, Any],
) -> ToolResult:
    """Run one local tool, in a thread, with the cancellation contract."""
    cancelled = threading.Event()
    # The task that runs this call. The lifecycle cancels it when the
    # process is asked to stop, and the registry holds it so the shutdown
    # can reach the call itself.
    task = asyncio.current_task()
    if lifecycle is not None and task is not None:
        lifecycle.register(task)
    try:

        def _run() -> ExecutorResult:
            key = registry.add(cancelled, task)
            if key is None:
                # A shutdown is under way: this call must not start a
                # child, so the tool does not run at all.
                raise _ServerStopping
            try:
                return catalog.executor.execute(spec.name, dict(arguments), cancelled=cancelled)
            finally:
                # Removed from the tool THREAD: the child is reaped by
                # then, so a drain that waits for the registry waits for
                # the children, not for the requests.
                registry.remove(key)

        result = await anyio.to_thread.run_sync(
            _run,
            limiter=limiter,
            abandon_on_cancel=True,
        )
    except _ServerStopping:
        # The server is stopping and this call arrived too late: it is
        # refused, and nothing ran, so there is nothing to undo.
        return _result(SHUTDOWN_REFUSAL, is_error=True)
    except BaseException:
        # Cancelled, or the executor raised. Setting the flag turns "stop
        # waiting" into "stop the child": the shell, git and grep poll it
        # and kill their process groups. The client gets no result, which
        # is what a cancelled request is.
        cancelled.set()
        raise
    finally:
        # The lifecycle is told in the frame that OWNS the request: this
        # one runs in the main thread, and the coordinator's shutdown
        # must not re-enter the signal handler from anywhere else.
        if lifecycle is not None and task is not None:
            lifecycle.unregister(task)
    return _result(result.content, is_error=not result.ok)


def _local_tool(
    spec: ToolSpec,
    catalog: ToolCatalog,
    registry: ActiveCalls,
    limiter: anyio.CapacityLimiter,
    lifecycle: CallRegistryPort | None,
) -> Tool:
    """One of the local project tools, as a FastMCP tool.

    The local catalog is a JSON schema, not a Pydantic model: the executor
    validates the arguments with `jsonschema` against exactly that schema,
    and the schema is what the catalog advertises. So the tool PUBLISHES that
    schema — the one the executor enforces — and its signature only carries
    what the framework needs to hand the arguments over.
    """
    schema = spec.input_schema
    properties: Mapping[str, Any] = schema.get("properties", {})
    required = set(schema.get("required", []))
    parameters = [
        inspect.Parameter(
            name,
            inspect.Parameter.KEYWORD_ONLY,
            annotation=_annotation(prop),
            default=(inspect.Parameter.empty if name in required else None),
        )
        for name, prop in properties.items()
    ]

    async def run_tool(**kwargs: Any) -> ToolResult:
        # An optional argument the caller did not send arrives as the
        # signature's default (None). The catalog's schema says what an
        # optional argument is, and None is not it, so the absent ones are
        # dropped here rather than handed to the executor as an explicit
        # null the schema would refuse.
        sent = {
            name: value for name, value in kwargs.items() if value is not None or name in required
        }
        return await _execute(spec, catalog, registry, limiter, lifecycle, sent)

    run_tool.__signature__ = inspect.Signature(parameters)  # ty: ignore[missing-attribute]
    run_tool.__annotations__ = {
        "return": ToolResult,
        **{name: _annotation(prop) for name, prop in properties.items()},
    }
    run_tool.__name__ = spec.name
    run_tool.__doc__ = spec.description
    tool = Tool.from_function(run_tool, name=spec.name, description=spec.description)
    # The published schema is the catalog's, byte for byte: the schema the
    # caller reads is the schema the executor refuses a call against.
    tool.parameters = spec.input_schema
    return tool


class _ReadOnlyGate(Middleware):
    """The read-only refusal, for the tools the profile withholds.

    A tool the read-only profile withholds answers with the contract's
    refusal rather than "unknown tool": the model asked for something real
    that this server is configured not to offer.
    """

    def __init__(self, withheld: frozenset[str]) -> None:
        self.withheld = withheld

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: Any) -> ToolResult:
        name = getattr(context.message, "name", "")
        if name in self.withheld:
            return _result(READ_ONLY_REFUSAL.format(name=name), is_error=True)
        return await call_next(context)


def create_server(
    catalog: ToolCatalog,
    *,
    name: str = "chatgpt-use",
    version: str = "0.0.1",
    max_concurrent_calls: int = MAX_CONCURRENT_TOOL_CALLS,
    active: ActiveCalls | None = None,
    lifecycle: CallRegistryPort | None = None,
    token: str | None = None,
) -> FastMCP:
    """The MCP server, with the catalog's tool surface.

    The framework owns the protocol; the catalog, the executor, the read-only
    refusal and the shape of a result are the product's own.

    `active` is the registry of the calls in flight and `lifecycle` the port
    that tells the process lifecycle about them; both are optional, so a server
    that is not part of a process with a lifecycle (a test, an embedding) works
    without them.
    """
    registry = active if active is not None else ActiveCalls()
    # One limiter for the whole server: the cap is on the machine's work, not
    # on one client's share of it. Created here rather than per call so two
    # concurrent calls actually see each other.
    limiter = anyio.CapacityLimiter(max_concurrent_calls)
    auth = None
    if token is not None:
        # FastMCP's own static bearer: the token is a token, and the 401 is
        # the framework's.
        auth = StaticTokenVerifier({token: {"client_id": "chatgpt-use", "scopes": []}})
    server = FastMCP(name, version=version, auth=auth)
    for spec in catalog.specs:
        server.add_tool(_local_tool(spec, catalog, registry, limiter, lifecycle))
    withheld = catalog.all_tool_names - {spec.name for spec in catalog.specs}
    if withheld:
        server.add_middleware(_ReadOnlyGate(frozenset(withheld)))
    return server


# -- the HTTP app ------------------------------------------------------------


class BodyLimit:
    """Bound the request bodies the server holds, and refuse a body over
    `max_bytes` while it is still streaming.

    `Content-Length` is not evidence: a client may send a chunked body with no
    length at all, or declare a small one and keep writing. The only honest
    limit is on the bytes as they arrive, so this reads them, counts them and
    stops as soon as the total goes over.

    The body is buffered up to the cap and then replayed to the app through a
    wrapped `receive`. That is the one shape that needs no cooperation from the
    app: an ASGI application consumes `receive` until it sees `more_body:
    False`, so handing it a finished body is a body it would have read anyway.
    Buffering at most `max_bytes` is exactly the memory this middleware exists
    to bound — as long as the body is not kept longer than the slot that let
    it in. The slot is taken BEFORE the body is read and given back when the
    response is sent, so a slot exists exactly while its body is alive, and a
    request that waits for a slot has not read its body yet: it holds no
    memory while it waits.

    The refusal is the contract's `limits.body_too_large`: `400` and a
    JSON-RPC `-32600` body — the request is unparseable as sent, not
    forbidden.

    Only `POST` carries a body on this transport; `GET` opens the SSE stream
    and `DELETE` tears a session down, so both pass through unmeasured.

    And only the bodies of the MCP ROUTE are measured: `path` names the one
    path this server publishes, and a POST to any other path goes to the
    router without being read and without taking a slot. A request nobody
    serves holds nothing, so it must not be able to spend what the real one
    needs.
    """

    #: The refusal body: `contract.json` → `error_codes["-32600"]`.
    TOO_LARGE: ClassVar[dict[str, Any]] = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32600,
            "message": "invalid request: the request body is too large",
        },
    }

    #: The refusal when the queue of waiting requests is full: `429`, and the
    #: same `-32000` shape the token gate uses, because it is the same class
    #: of answer — the request is understood and refused.
    #: The refusal when the body did not arrive in time: `408`, same shape.
    TOO_SLOW: ClassVar[dict[str, Any]] = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32000,
            "message": f"request timeout: the body did not arrive within {BODY_READ_TIMEOUT:g}s",
        },
    }

    TOO_MANY: ClassVar[dict[str, Any]] = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {
            "code": -32000,
            "message": "too many requests: the server is already handling "
            f"{MAX_CONCURRENT_BODIES} requests and its queue is full",
        },
    }

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int = MAX_BODY_BYTES,
        max_concurrent: int = MAX_CONCURRENT_BODIES,
        read_timeout: float = BODY_READ_TIMEOUT,
        path: str | None = None,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.max_concurrent = max_concurrent
        self.read_timeout = read_timeout
        #: The path this middleware measures. `None` measures every POST.
        #:
        #: The server publishes ONE route (`/mcp`), and a request to any
        #: other path is nobody's answer: the router refuses it. Buffering
        #: such a body would spend a body slot on a request that holds
        #: nothing — and a client with no token could take every slot with
        #: slow POSTs to a path that does not exist. So the limit is on the
        #: bodies of the MCP route, and the others go to the router unread.
        self.path = path
        # A capacity limiter, not a counter: a request that cannot get a slot
        # waits for one, in the order it asked. `borrowed_tokens` is how the
        # tests see whether a slot came back.
        self._slots = anyio.CapacityLimiter(max_concurrent)
        # The requests this middleware is holding: the ones that have a slot
        # and the ones waiting for one. The waiters hold no body — they have
        # not read it — but they are connections the server owes an answer to,
        # so the queue is bounded as well.
        self._pending = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        if self.path is not None and scope.get("path") != self.path:
            # Not the MCP route: the body is the router's business. No slot
            # is taken and no byte is read, so an unknown path cannot be used
            # to hold the bodies of the real one.
            await self.app(scope, receive, send)
            return

        if self._pending >= 2 * self.max_concurrent:
            # Refused, not queued: the queue of waiting requests is bounded,
            # and an answer the client can act on beats waiting without end.
            await self._refuse(send, self.TOO_MANY, 429)
            return
        self._pending += 1
        try:
            # The slot is taken BEFORE the body is read. A request that waits
            # for one has not read its body, so it holds no memory while it
            # waits: that is what makes this limit a bound on the bodies the
            # server holds, and not a bound on the number of callers waiting.
            async with self._slots:
                body = await self._read_body(receive, send)
                if body is None:
                    # Refused while reading (too large, too slow, disconnected).
                    return
                await self._serve(scope, receive, send, body)
        finally:
            self._pending -= 1

    async def _read_body(self, receive: Receive, send: Send) -> bytes | None:
        """Buffer the body. None when the request was refused or dropped."""
        chunks: list[bytes] = []
        size = 0
        finished = False
        # The WHOLE read has a deadline, not the gap between two chunks: a
        # client that sends one byte at a time is bounded by it too. Without
        # this, the slot it holds is taken for as long as it likes.
        with anyio.move_on_after(self.read_timeout) as deadline:
            while not finished:
                message = await receive()
                if message.get("type") != "http.request":
                    # A disconnect before the body ended: nothing to answer, and
                    # nothing more to hold either — the buffer goes out of scope
                    # with this frame, and the slot is released by the caller.
                    return None
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > self.max_bytes:
                    await self._refuse(send, self.TOO_LARGE, 400)
                    return None
                chunks.append(chunk)
                finished = not message.get("more_body", False)
        if deadline.cancelled_caught or not finished:
            # Late, and only part of it: 408, because the request was not wrong,
            # it never arrived.
            await self._refuse(send, self.TOO_SLOW, 408)
            return None
        return b"".join(chunks)

    async def _serve(self, scope: Scope, receive: Receive, send: Send, body: bytes) -> None:
        """Hand the buffered body to the app, as if it had just arrived."""
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if replayed:
                # The body is spent; only a disconnect can follow it.
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)

    async def _refuse(self, send: Send, payload: Mapping[str, Any], status: int) -> None:
        body = json.dumps(payload).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class TokenGateVerifier(Protocol):
    """What the token gate asks: does this presented token pass?

    The scope of the request is passed along: a token can be bound to a
    resource (RFC 8707), and only the request knows which resources this
    server serves for it.
    """

    def accepts(self, presented: str | None, scope: Mapping[str, Any] | None = None) -> bool: ...


class TokenGate:
    """The token gate of the OAUTH mode, around whatever app serves the tools.

    In token mode the gate is the framework's (`StaticTokenVerifier`), and only
    the `?token=` form is ours. In oauth mode the bearer is an access token
    this server issued, and the gate below is what checks it: the token is
    bound to a resource (RFC 8707), and only the request knows which resources
    this server serves for it.
    """

    #: The unauthorized body, byte for byte from the contract.
    UNAUTHORIZED: ClassVar[dict[str, Any]] = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32000, "message": "unauthorized: invalid or missing token"},
    }

    def __init__(
        self, app: ASGIApp, verifier: TokenGateVerifier, *, allow_query: bool = True
    ) -> None:
        self.app = app
        self.verifier = verifier
        #: The `?token=` form. Token mode has it; OAuth mode does not —
        #: there the bearer is an access token, and a URL that carries it
        #: lands in every log between the client and the server.
        self.allow_query = allow_query

    #: The methods that can read or change state on the Streamable HTTP
    #: transport: `POST` (JSON-RPC), `GET` (the server-to-client SSE stream) and
    #: `DELETE` (session teardown). `OPTIONS` is a CORS preflight and carries no
    #: data, so it passes unauthenticated — blocking it would break browsers
    #: without protecting anything.
    GUARDED = frozenset({"POST", "GET", "DELETE"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        is_http = scope.get("type") == "http"
        guarded = is_http and scope.get("method") in self.GUARDED
        if guarded and not self.verifier.accepts(_presented(scope, self.allow_query), scope):
            body = json.dumps(self.UNAUTHORIZED).encode()
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode()),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


class QueryToken:
    """The `?token=` form, as a wrapper around the framework's gate.

    The framework's gate reads the `Authorization` header. A client that can
    only put the token in the query string is answered by turning it into that
    header here — in front of the framework's app, so the gate sees a bearer
    and not a query string.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") == "http":
            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            presented = query.get("token", [""])[0]
            if hmac.compare_digest(presented.encode(), self.token.encode()):
                headers = [
                    (key, value)
                    for key, value in scope.get("headers", [])
                    if key != b"authorization"
                ]
                headers.append((b"authorization", f"Bearer {self.token}".encode()))
                scope = {**scope, "headers": headers}
        await self.app(scope, receive, send)


class StaticTokenGate:
    """The framework's own bearer check, in front of the body reader.

    FastMCP's gate lives INSIDE the transport, and `BodyLimit` wraps the
    transport: so the body of a POST was read and buffered before the token
    was looked at. A client with no token could therefore take every body
    slot and hold it with a body that dribbles, and keep legitimate callers
    out — a request that is refused still spent a slot.

    This is the same check, the same verifier and the same 401, one step
    further out. The framework's gate still guards the route behind it: this
    one answers earlier, it does not replace it.

    Only the POSTs of the MCP route are gated here: they are the ones that
    carry a body, and a body is what a body slot is spent on. Every other
    request is the transport's business.
    """

    def __init__(self, app: ASGIApp, verifier: StaticTokenVerifier) -> None:
        self.app = app
        #: The framework's own chain: the bearer is verified by the verifier
        #: the transport uses, and the 401 is the framework's — an empty body
        #: and a `WWW-Authenticate: Bearer` when no token was presented, and
        #: an `invalid_token` body when one was presented and refused.
        self.gate = AuthenticationMiddleware(
            RequireAuthMiddleware(
                app,
                verifier.required_scopes,
                None,
                verifier.challenge_scopes,
            ),
            backend=BearerAuthBackend(verifier),
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and scope.get("path") == MCP_PATH
        ):
            await self.gate(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _presented(scope: Mapping[str, Any], allow_query: bool = True) -> str | None:
    """The token the request presents: the bearer header, else `?token=`."""
    for name, value in scope.get("headers") or ():
        if name.lower() == b"authorization":
            text = value.decode("latin-1")
            if text.lower().startswith("bearer "):
                return text[len("bearer ") :].strip()
            return None
    if not allow_query:
        return None
    query = scope.get("query_string") or b""
    values = parse_qs(query.decode("latin-1")).get("token")
    return values[0] if values else None


def build_app(
    catalog: ToolCatalog,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    token: str | None = None,
    oauth: OAuthServer | None = None,
    active: ActiveCalls | None = None,
    lifecycle: CallRegistryPort | None = None,
) -> ASGIApp:
    """The ASGI app the server serves: the framework's transport behind ours.

    Split out of `serve_http` so the app can be served — and driven by a real
    MCP client — without the process-level half of the server.
    """
    registry = active if active is not None else ActiveCalls()
    server = create_server(catalog, active=registry, lifecycle=lifecycle, token=token)
    app: ASGIApp = server.http_app(
        path=MCP_PATH,
        json_response=True,
        stateless_http=True,
        # The framework's own request-body limit, in bytes. `BodyLimit` below
        # exists, but not for this: the framework has the size, and has no
        # hook for the CONCURRENCY of buffering or for the read deadline —
        # which is what the rest of this middleware is about.
        max_request_body_size=MAX_BODY_BYTES,
    )
    # BodyLimit is INNER and the gate is OUTER, which is the only order that
    # makes the token a gate rather than a filter. Wrapping the other way round
    # meant an unauthenticated POST had its body read and buffered first — so a
    # client with no token could hold every body slot and block legitimate
    # callers.
    #
    # The limit is on the bodies of the MCP route only: a POST to any other
    # path is nobody's answer, and reading it would spend a body slot on a
    # request that holds nothing — a client with no token could then take
    # every slot with slow POSTs to a path that does not exist.
    app = BodyLimit(app, path=MCP_PATH)
    if oauth is not None:
        # OAuth mode: the bearer is an access token this server issued, and
        # the framework's gate does not know about it. The gate below answers
        # both modes the same way.
        app = TokenGate(app, OAuthTokenVerifier(oauth.provider, oauth.policy), allow_query=False)
    elif token is not None:
        # Token mode: the framework's gate, with the query form in front of
        # it — a connector that cannot send a header can only put the token
        # in the query string.
        #
        # The framework's gate is INSIDE the transport, so `BodyLimit` used to
        # read the body of a POST whose token was refused — and a refused
        # request still took a body slot. The same verifier and the same 401,
        # one step further out: `StaticTokenGate` answers before the body is
        # touched, and the framework's gate still guards the route behind it.
        verifier = server.auth
        if not isinstance(verifier, StaticTokenVerifier):
            raise RuntimeError("the token mode needs the static verifier")
        app = QueryToken(StaticTokenGate(app, verifier), token)
    if oauth is not None:
        # The OAuth endpoints are OUTERMOST: they are how a client GETS a
        # token, so they must not sit behind the gate that asks for one.
        app = OAuthApp(app, oauth.routes)
    return app


@contextlib.contextmanager
def _no_signal_handling() -> Generator[None]:
    """Uvicorn's signal handling, turned off.

    Uvicorn installs a handler for SIGINT and one for SIGTERM when it serves,
    and it does it with `signal.signal` — which only works in the main
    thread. This server runs in the main thread but does NOT own the signals:
    SIGTERM belongs to the lifecycle coordinator, which cancels the runs that
    own children and then lets the process die of the signal; SIGINT belongs
    to the server itself. Two owners for one signal means the other one is
    never heard.
    """
    yield


def build_server(app: ASGIApp, *, host: str, port: int) -> Any:
    """The uvicorn server for `app`, with this process's signal ownership.

    Uvicorn installs handlers for SIGINT and SIGTERM in `capture_signals`. This
    process has its own owners — SIGTERM belongs to the lifecycle coordinator,
    SIGINT to the server — and two owners for one signal means one of them
    never fires.
    """
    import uvicorn

    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="warning",
        # No uvicorn access log: every line of it is a request, and a request
        # may carry `?token=` from a connector that cannot send a header.
        #
        # This is NOT protection for the query form — the tunnel in front of
        # this server logs the URI too, and nothing here can reach that log.
        # `docs/mcp-http.md` states the risk plainly: prefer the bearer header,
        # and scrub the query string in the tunnel's own log.
        access_log=False,
        # Uvicorn's own default is to wait forever for the responses in
        # flight, which turns one client that keeps a connection open into a
        # shutdown that never finishes.
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
        # Uvicorn's own proxy-header middleware is OFF. It rewrites the
        # peer address into the one the client claims, and this server
        # decides for itself whether a forwarding header is believed: the
        # peer has to be on `CHATGPT_USE_TRUSTED_PROXIES` first
        # (`oauth._forwarded_issuer`). Uvicorn's default trusts every
        # loopback peer, which would make that decision for it — and
        # `forwarded-allow-ips="*"` would trust every client on earth.
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    server.capture_signals = _no_signal_handling
    return server


async def serve_http(
    catalog: ToolCatalog,
    *,
    host: str,
    port: int,
    token: str | None = None,
    oauth: OAuthServer | None = None,
    lifecycle: CallRegistryPort | None = None,
) -> None:
    """Serve the tools over the framework's Streamable HTTP transport.

    Without a token, the server is open (the contract's "no token configured"
    case). With one, the framework's bearer gate answers every request.

    Async on purpose: the server runs INSIDE the CLI's event loop, so the
    lifecycle that owns the process's SIGTERM also owns this server's task,
    and a signal that arrives cancels the calls in flight before the process
    goes away. A blocking server in a worker thread could do neither.
    """
    active = ActiveCalls()
    app = build_app(
        catalog,
        host=host,
        port=port,
        token=token,
        oauth=oauth,
        active=active,
        lifecycle=lifecycle,
    )
    _install_token_redaction(token)
    server = build_server(app, host=host, port=port)

    def _on_sigint() -> None:
        """SIGINT: stop the calls in flight, then let uvicorn shut down."""
        active.cancel_all()
        server.should_exit = True

    loop = asyncio.get_running_loop()
    try:
        loop.add_signal_handler(signal.SIGINT, _on_sigint)
    except NotImplementedError:
        # Windows has no `add_signal_handler`: the handler runs in the main
        # thread between bytecodes instead.
        signal.signal(signal.SIGINT, lambda *_: _on_sigint())

    task = asyncio.current_task()
    if lifecycle is not None and task is not None:
        # The server task is registered with the lifecycle, so a SIGTERM
        # reaches it: the coordinator cancels it, and the cleanup below runs.
        lifecycle.register(task)
    #: The error that stopped the server, if anything did. The cleanup that
    #: follows must not replace it: the first failure is the one that says
    #: what went wrong.
    primary: BaseException | None = None
    cleanup = Cleanup()
    try:
        await server.serve()
    except BaseException as exc:
        primary = exc
    try:
        # The shutdown has THREE stages, and they are INDEPENDENT: the flag
        # that cancels the calls in flight, the drain that waits for them to
        # end, and the close that stops what the executor owns. A stage that
        # fails must not skip the next one - the executor is the thing that
        # owns the children, and a stage that raised is not a reason to leave
        # it open.
        #
        # Whatever stopped the server, the calls in flight stop with it: the
        # flag kills their children, and the drain waits for the children to
        # be reaped before the process is allowed to go.
        try:
            active.cancel_all()
        except Exception as exc:
            cleanup.fail("bash: the tool calls in flight could not be cancelled", str(exc))
        drained = False
        try:
            drained = await active.drain(CALL_DRAIN_TIMEOUT)
        except asyncio.CancelledError as exc:
            # A cancellation landed on the drain. The cleanup is not over:
            # the calls were cancelled, and the executor still has to be
            # closed - so the cancellation is kept and the cleanup goes on.
            if primary is None:
                primary = exc
        except Exception as exc:
            cleanup.fail("bash: remote tool calls did not finish before shutdown", str(exc))
        if not drained:
            cleanup.fail("bash: remote tool calls did not finish before shutdown")
        # The executor is closed even when the drain did not finish: it is
        # the thing that owns the children, and a close that reports what it
        # could not stop is better than an executor nobody closed.
        try:
            closed = bool(catalog.executor.close())
        except Exception as exc:
            cleanup.fail("bash: could not stop all processes", str(exc))
        else:
            if not closed:
                cleanup.fail("bash: could not stop all processes")
    except Exception as exc:
        # A cleanup that raises must not replace the error that stopped the
        # server: the error that says what went wrong is kept, and the
        # failure of the cleanup is recorded beside it.
        cleanup.failures.append(f"bash: the shutdown cleanup failed: {exc}")
    finally:
        # The registration is dropped on EVERY path: a task that is still
        # registered would keep the shutdown waiting for a server that has
        # already gone.
        if lifecycle is not None and task is not None:
            lifecycle.unregister(task)
    if primary is not None:
        if not cleanup.ok:
            # The failure of the cleanup does not replace the failure that
            # stopped the server - it is said BESIDE it, so neither of the
            # two is lost.
            primary.add_note(f"shutdown cleanup: {cleanup.reasons}")
        raise primary
    if not cleanup.ok:
        # EVERY failure of the shutdown is named: a report that names only
        # the first of them hides the others.
        raise RuntimeError(cleanup.reasons)


def _install_token_redaction(token: str | None) -> None:
    """Make sure the token cannot surface through an IN-PROCESS logger.

    `access_log=False` covers uvicorn's own logging, but a 401 from the gate, an
    error traceback or a third-party logger could still quote a URL. Redacting
    the literal secret at the logging filter is the belt to that brace.

    The scope is exactly this process. A reverse proxy in front of the server
    writes its own access log, in another process, before the request gets
    here — nothing in this module can reach it. `docs/mcp-http.md` says so,
    and asks the operator to scrub the query string there instead of reading
    this filter as full protection.
    """
    if not token:
        return
    import logging

    class _Redact(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            if token in record.getMessage():
                record.msg = str(record.getMessage()).replace(token, "<redacted>")
                record.args = ()
            return True

    redact = _Redact()
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "mcp", "starlette", "fastmcp"):
        logging.getLogger(name).addFilter(redact)


async def run(
    catalog: ToolCatalog,
    *,
    host: str,
    port: int,
    cwd: Path,
    profile: str,
    permission_mode: PermissionMode,
    token: str | None,
    skills_label: str,
    bash_timeout: int,
    oauth: OAuthServer | None = None,
    lifecycle: CallRegistryPort | None = None,
) -> None:
    """`chatgpt-use mcp`: announce, then serve until stopped."""
    _announce(
        host, port, cwd, profile, permission_mode, token, skills_label, bash_timeout, oauth=oauth
    )
    await serve_http(catalog, host=host, port=port, token=token, oauth=oauth, lifecycle=lifecycle)


def _announce(
    host: str,
    port: int,
    cwd: Path,
    profile: str,
    permission_mode: PermissionMode,
    token: str | None,
    skills_label: str,
    bash_timeout: int = 0,
    oauth: OAuthServer | None = None,
) -> None:
    """The startup lines the reference prints, on stderr."""

    def line(text: str) -> None:
        print(text, file=sys.stderr)

    line(f"[mcp] listening on http://{host}:{port}{MCP_PATH}")
    line(f"[mcp] cwd: {cwd}")
    summary = (
        "ALL tools incl. write_file + bash — trusted/local only"
        if profile == "full"
        else "read_file/list_dir/grep"
    )
    line(f"[mcp] profile: {profile} ({summary})")
    if profile == "full":
        limit = "no timeout" if bash_timeout == 0 else f"{bash_timeout}s/command timeout"
        line(f"[mcp] bash: persistent terminal (cwd + env persist; {limit})")
        # A REMOTE caller has nobody to ask, so file writes are auto-approved
        # (review P1). Saying so here is not decoration: `--permission-mode`
        # gates BASH, and a banner that printed only "bash gating: safe" let an
        # operator believe write_file and edit_file were gated too.
        line(
            "[mcp] files: write_file + edit_file are AUTO-APPROVED on this server — "
            "no confirmation is possible over HTTP. --permission-mode gates bash ONLY."
        )
        if permission_mode is PermissionMode.dangerous:
            line(
                "[mcp] WARNING: --permission-mode dangerous → UNRESTRICTED shell. Anyone with "
                "the URL + token gets a terminal on this machine. Keep the token secret; "
                "prefer not tunneling."
            )
        else:
            line(f"[mcp] bash gating: --permission-mode {permission_mode.value}")
            line(
                "[mcp] note: that gating does NOT cover write_file/edit_file — anyone with "
                "the URL + token can still change files in this workspace."
            )
    line(f"[mcp] skills: {skills_label}")
    if oauth is not None:
        line(
            "[mcp] auth: OAuth 2.1 + PKCE — the authorization form asks for the "
            "shared secret; the MCP route accepts the access token it issues"
        )
    else:
        line(
            "[mcp] auth: Bearer token required"
            if token
            else "[mcp] auth: NONE — consider --token when tunneling"
        )
    line(f"[mcp] tunnel hint: expose with  cloudflared tunnel --url http://{host}:{port}")
