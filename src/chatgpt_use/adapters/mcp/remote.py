"""The remote MCP server: local project tools for ChatGPT (issue #18).

`docs/contract/contract.json` → `mcp.http_server` and → `tools` are the
arbiter: the tool catalog, the argument shapes, the result shape and the
authentication modes.

This server is the one a *regular* GPT talks to through a tunnel. ChatGPT
supports native MCP tool-calling, so this is the no-role-play path: the tools
are real MCP tools, and the model calls them server-side.

The transport is the official SDK's Streamable HTTP (`mcp` v2, `streamable_http_app`),
as ADR 0001 asks: the handshake, capability negotiation, session management and
JSON-RPC framing are the SDK's, never hand-written here. Two documented
divergences from the frozen wire are recorded in `docs/mcp-http.md`:

- the SDK answers a notification with `202` where the Rust reference answers
  `204`, and rejects an unparseable body with `400` where the reference answers
  `200` plus a JSON-RPC `-32700` body;
- the handshake negotiates the SDK's own protocol versions.

Both are transport behaviour a compliant client must tolerate; the *tool*
surface — names, descriptions, schemas, results and `structuredContent` — is
the contract's, and is what this module decides.

`agent-mcp` (the caller-facing stdio server) is a different server on purpose:
it exposes only `ask/status/resume/cancel` and never local shell or filesystem
tools. Nothing in this module is reachable from it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import signal
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol

import anyio
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.lowlevel import Server
from mcp.shared.exceptions import MCPError
from mcp.types import (
    CallToolResult,
    ListToolsResult,
    RequestParams,
    TextContent,
    Tool,
)

from ...domain.enums import PermissionMode
from ...domain.packets import ToolResult, ToolSpec
from .oauth import OAuthApp, OAuthServer, OAuthTokenVerifier

__all__ = [
    "MAX_BODY_BYTES",
    "MAX_CONCURRENT_TOOL_CALLS",
    "READ_ONLY_REFUSAL",
    "SHUTDOWN_REFUSAL",
    "ActiveCalls",
    "BearerVerifier",
    "BodyLimit",
    "CallRegistryPort",
    "PathAlias",
    "ToolCatalog",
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
#: (The slot used to be released as soon as the body was read, while the body
#: stayed alive until the request was answered: the bound was then the number
#: of WAITING requests, which is not a bound at all.)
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


class _ServerStopping(Exception):
    """Raised in the tool thread when the shutdown beat the call.

    The call is REFUSED, not failed: nothing ran, so nothing has to be undone.
    """


class ToolCallParams(RequestParams):
    """The params of a `tools/call` request.

    Both fields are optional here on purpose: a request without a name is the
    contract's `-32602`-style refusal, and that answer is ours to write.
    """

    name: str | None = None
    arguments: dict[str, Any] | None = None


class ListToolsParams(RequestParams):
    """`tools/list` carries no required params of ours."""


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
    ) -> ToolResult:
        """Run one tool. `cancelled` is set when the caller stops waiting."""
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


#: What this module keeps, and why the declarative server does not replace it.
#:
#: The review proposed moving both servers onto the SDK's declarative API
#: (FastMCP, renamed `MCPServer` in `mcp` 2.x). That was tried and rejected
#: for TWO reasons, each measured against the frozen contract rather than
#: argued:
#:
#: 1. **The tool CATALOG cannot be declared this way.** A declarative tool
#:    publishes the JSON Schema Pydantic derives from its signature, and there
#:    is no supported way to substitute one. The contract fixes the exact
#:    spelling, so the published schema would have to become a generated one and
#:    `contract.json` rewritten to match — a change to the frozen wire for no
#:    behaviour. (The stdio server's catalog IS now generated from its argument
#:    models, with the contract as the test's expectation; see `server.py`.)
#: 2. **It cannot answer `-32602` for invalid arguments.** The declarative
#:    path raises `ToolError` from its signature validation, which becomes a
#:    TOOL-level error rather than a JSON-RPC `invalid params` error
#:    (`contract.json` → `mcp.stdio_server.methods.tools/call.error`,
#:    `invalid arguments for ask: unknown argument "promptx"`). Measured: the
#:    declarative server answers with a result, not with the contract's error.
#:
#: What the SDK DOES own here is already the SDK's: the transport
#: (`streamable_http_app`), the handshake and session management, the bearer
#: middleware, and now the request-body size (`max_request_body_size`). The
#: pieces below are the ones no SDK hook covers: the contract's token gate
#: (including its `?token=` form), the concurrency of BODY buffering, the read
#: deadline, and the contract's result shape.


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


def create_server(
    catalog: ToolCatalog,
    *,
    name: str = "chatgpt-use",
    version: str = "0.0.1",
    max_concurrent_calls: int = MAX_CONCURRENT_TOOL_CALLS,
    active: ActiveCalls | None = None,
    lifecycle: CallRegistryPort | None = None,
) -> Server[Any]:
    """The SDK server, with the contract's tool surface.

    The SDK owns the protocol; the catalog, the read-only refusal and the shape
    of a result are the contract's.

    `active` is the registry of the calls in flight and `lifecycle` the port
    that tells the process lifecycle about them; both are optional, so a server
    that is not part of a process with a lifecycle (a test, an embedding) works
    without them.
    """
    exposed = {spec.name for spec in catalog.specs}
    # One limiter for the whole server: the cap is on the machine's work, not
    # on one client's share of it. Created here rather than per call so two
    # concurrent calls actually see each other.
    limiter = anyio.CapacityLimiter(max_concurrent_calls)
    registry = active if active is not None else ActiveCalls()

    async def list_tools(_ctx: Any, _params: ListToolsParams) -> ListToolsResult:
        return ListToolsResult(
            tools=[
                Tool(
                    name=spec.name,
                    description=spec.description,
                    input_schema=spec.input_schema,
                )
                for spec in catalog.specs
            ]
        )

    async def call_tool(_ctx: Any, params: ToolCallParams) -> CallToolResult:
        name = params.name
        if not isinstance(name, str) or not name:
            # The contract's `-32602`: the request is wrong, not the server.
            # A plain exception would become `-32603`, which says the server
            # broke — and the SDK is what turns one into the other.
            raise MCPError(-32602, "tools/call: missing required param 'name'")
        if name not in exposed:
            # A tool the read-only profile withholds answers with the
            # contract's refusal rather than "unknown tool": the model asked
            # for something real that this server is configured not to offer.
            if catalog.read_only and name in catalog.all_tool_names:
                return _result(READ_ONLY_REFUSAL.format(name=name), is_error=True)
            return _result(f"tools/call: unknown tool '{name}'", is_error=True)
        arguments = params.arguments or {}
        # NO execution evidence is recorded here, and none can be: this server
        # sees a call, but not WHICH REQUEST it belongs to, so anything it wrote
        # would be global — raised by a concurrent client and by a call the
        # executor rejected. That hook existed and was removed (see the note on
        # `ToolCatalog`); `work` reports `incomplete` for the same reason.
        #
        # The flag this call hands to the executor. A client that cancels a
        # long `bash` must stop the child, not merely stop the server waiting
        # for it (review P1.3): the thread cannot be killed, so the executor
        # polls this and kills its own process group.
        cancelled = threading.Event()
        # The task that runs this call. The lifecycle cancels it when the
        # process is asked to stop, and the registry holds it so the shutdown
        # can reach the call itself.
        task = asyncio.current_task()
        if lifecycle is not None and task is not None:
            lifecycle.register(task)
        try:
            # The limiter waits instead of raising: a call over the cap is
            # queued, and the caller reads a result a little later rather than
            # an error it cannot act on.
            #
            # `abandon_on_cancel=True` is what makes the cancellation reach
            # THIS frame at once, so the flag below is set while the child is
            # still running. With the wait held (the default), the flag would
            # be set only after the tool had already finished — the defect the
            # local agent loop had, in the same shape.
            def _run() -> ToolResult:
                key = registry.add(cancelled, task)
                if key is None:
                    # A shutdown is under way: this call must not start a
                    # child, so the tool does not run at all.
                    raise _ServerStopping
                try:
                    return catalog.executor.execute(name, dict(arguments), cancelled=cancelled)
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

    server: Server[Any] = Server(name, version=version)
    server.add_request_handler("tools/list", ListToolsParams, list_tools)
    server.add_request_handler("tools/call", ToolCallParams, call_tool)
    return server


def _result(text: str, *, is_error: bool) -> CallToolResult:
    """`contract.json` → `tools.mcp_result`: one text block and `isError`."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content={"content": text, "isError": is_error},
        is_error=is_error,
    )


class BearerVerifier:
    """Token mode: one shared secret, from `--token` or the `init` file.

    Constant-time comparison, because a tunnel puts this on the open internet
    and a byte-by-byte early return is a timing oracle. `None` means no token
    is configured, and the contract says such a server accepts every request.
    """

    def __init__(self, token: str | None) -> None:
        self.token = token

    def accepts(self, presented: str | None, scope: Mapping[str, Any] | None = None) -> bool:
        if self.token is None:
            return True
        return presented is not None and hmac.compare_digest(presented, self.token)


class StaticTokenVerifier:
    """The SDK's `TokenVerifier` over the shared secret.

    The SDK's bearer middleware calls this for every request, so token mode and
    OAuth mode share one gate: what differs is what `verify_token` accepts.
    """

    def __init__(self, accepted: Mapping[str, AccessToken]) -> None:
        self._accepted = dict(accepted)

    async def verify_token(self, token: str) -> AccessToken | None:
        for candidate, access in self._accepted.items():
            if hmac.compare_digest(token, candidate):
                return access
        return None


@contextlib.contextmanager
def _no_signal_handling() -> Iterator[None]:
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


class PathAlias:
    """One ASGI app, served under a second URL as well.

    The SDK's Streamable HTTP app mounts ONE route, and the contract
    publishes two URLs for it: `POST /` and `POST /mcp`. The alias rewrites
    the second path to the first, so a client that was told `/mcp` reaches
    the same server a client that was told `/` reaches — instead of the
    contract promising an endpoint nothing serves.
    """

    def __init__(self, app: object, alias: str = "/mcp", target: str = "/") -> None:
        self.app = app
        self.alias = alias
        self.target = target

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and scope.get("path") == self.alias:
            scope = {**scope, "path": self.target, "raw_path": self.target.encode()}
        await self.app(scope, receive, send)  # type: ignore[operator]


def build_app(
    catalog: ToolCatalog,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    verifier: TokenVerifier | None = None,
    resource_url: str | None = None,
    issuer_url: str | None = None,
    token: str | None = None,
    oauth: OAuthServer | None = None,
    active: ActiveCalls | None = None,
    lifecycle: CallRegistryPort | None = None,
) -> Any:
    """The ASGI app the server serves: the SDK's transport behind the contract.

    Split out of `serve_http` so the app can be served — and driven by a real
    MCP client — without the process-level half of the server.
    """
    from mcp.server.auth.settings import AuthSettings

    registry = active if active is not None else ActiveCalls()
    server = create_server(catalog, active=registry, lifecycle=lifecycle)
    auth = None
    if verifier is not None and resource_url is not None and issuer_url is not None:
        from pydantic import AnyHttpUrl

        auth = AuthSettings(
            issuer_url=AnyHttpUrl(issuer_url),
            resource_server_url=AnyHttpUrl(resource_url),
        )
    app = server.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        # The SDK's own request-body limit, in bytes. `BodyLimit` below still
        # exists, but not for this: the SDK has the size, and has no hook for
        # the CONCURRENCY of buffering or for the read deadline — which is what
        # the rest of this middleware is about.
        max_request_body_size=MAX_BODY_BYTES,
        auth=auth,
        token_verifier=verifier,
        host=host,
    )
    # BodyLimit is INNER and TokenGate is OUTER, which is the only order that
    # makes the token a gate rather than a filter. Wrapping the other way round
    # meant an unauthenticated POST had its body read and buffered first — so a
    # client with no token could hold every body slot and block legitimate
    # callers, and the "unauthenticated bodies are never buffered" comment
    # beside this code described something the code did not do.
    #
    # The token check reads a header, so nothing about it needs the body.
    app = BodyLimit(app)
    if oauth is not None:
        # OAuth mode: the bearer is an access token this server issued. The
        # SDK's own bearer middleware stays out of it — its 401 is not the
        # contract's body, and the contract's gate answers both modes the
        # same way.
        app = TokenGate(app, OAuthTokenVerifier(oauth.provider, oauth.policy), allow_query=False)
    elif token is not None:
        # Token mode: the contract's own gate. The SDK's bearer middleware is
        # the OAuth path (`?token=` is not part of it), and the contract fixes
        # both the header and the query form plus the -32000 body.
        app = TokenGate(app, BearerVerifier(token))
    # The contract publishes two URLs for the one route the SDK mounts. The
    # alias is OUTERMOST, so both of them reach the same server — and the
    # token gate still sees the request before any body is read.
    app = PathAlias(app)
    if oauth is not None:
        # The OAuth endpoints are OUTERMOST: they are how a client GETS a
        # token, so they must not sit behind the gate that asks for one.
        app = OAuthApp(app, oauth.routes)
    return app


def build_server(app: object, *, host: str, port: int) -> Any:
    """The uvicorn server for `app`, with this process's signal ownership.

    Uvicorn installs handlers for SIGINT and SIGTERM in `capture_signals`. This
    process has its own owners — SIGTERM belongs to the lifecycle coordinator,
    SIGINT to the server — and two owners for one signal means one of them
    never fires.
    """
    import uvicorn

    config = uvicorn.Config(
        app,  # type: ignore[arg-type]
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
    server.capture_signals = _no_signal_handling  # type: ignore[method-assign]
    return server


async def serve_http(
    catalog: ToolCatalog,
    *,
    host: str,
    port: int,
    verifier: TokenVerifier | None = None,
    resource_url: str | None = None,
    issuer_url: str | None = None,
    token: str | None = None,
    oauth: OAuthServer | None = None,
    lifecycle: CallRegistryPort | None = None,
) -> None:
    """Serve the tools over the SDK's Streamable HTTP transport.

    Without `verifier`, the server is open (the contract's "no token
    configured" case). With one, the SDK's bearer middleware gates every
    request, including the OAuth-issued access tokens.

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
        verifier=verifier,
        resource_url=resource_url,
        issuer_url=issuer_url,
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
    try:
        await server.serve()
    finally:
        # Whatever stopped the server, the calls in flight stop with it: the
        # flag kills their children, and the drain waits for the children to
        # be reaped before the process is allowed to go.
        active.cancel_all()
        with contextlib.suppress(asyncio.CancelledError):
            await active.drain(CALL_DRAIN_TIMEOUT)
        if lifecycle is not None and task is not None:
            lifecycle.unregister(task)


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
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "mcp", "starlette"):
        logging.getLogger(name).addFilter(redact)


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

    The refusal is the contract's `limits.body_too_large`: `400` and a JSON-RPC
    `-32600` body — the request is unparseable as sent, not forbidden.

    Only `POST` carries a body on this transport; `GET` opens the SSE stream
    and `DELETE` tears a session down, so both pass through unmeasured.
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
        app: object,
        *,
        max_bytes: int = MAX_BODY_BYTES,
        max_concurrent: int = MAX_CONCURRENT_BODIES,
        read_timeout: float = BODY_READ_TIMEOUT,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.max_concurrent = max_concurrent
        self.read_timeout = read_timeout
        # A capacity limiter, not a counter: a request that cannot get a slot
        # waits for one, in the order it asked. `borrowed_tokens` is how the
        # tests see whether a slot came back.
        self._slots = anyio.CapacityLimiter(max_concurrent)
        # The requests this middleware is holding: the ones that have a slot
        # and the ones waiting for one. The waiters hold no body — they have
        # not read it — but they are connections the server owes an answer to,
        # so the queue is bounded as well.
        self._pending = 0

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)  # type: ignore[operator]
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

    async def _read_body(self, receive: Any, send: Any) -> bytes | None:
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

    async def _serve(self, scope: dict[str, Any], receive: Any, send: Any, body: bytes) -> None:
        """Hand the buffered body to the app, as if it had just arrived."""
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if replayed:
                # The body is spent; only a disconnect can follow it.
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)  # type: ignore[operator]

    async def _refuse(self, send: Any, payload: Mapping[str, Any], status: int) -> None:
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
    """The contract's token gate, around whatever ASGI app serves the tools.

    `contract.json` → `mcp.http_server.auth`: `Authorization: Bearer <token>`
    or `?token=<token>`, answered with `401` and a JSON-RPC `-32000` body
    otherwise. A bearer of the right token is accepted even when the SDK's own
    middleware is in place, so the two gates cannot disagree.
    """

    #: The unauthorized body, byte for byte from the contract.
    UNAUTHORIZED: ClassVar[dict[str, Any]] = {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32000, "message": "unauthorized: invalid or missing token"},
    }

    def __init__(
        self, app: object, verifier: TokenGateVerifier, *, allow_query: bool = True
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

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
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
        await self.app(scope, receive, send)  # type: ignore[operator]


def _presented(scope: Mapping[str, Any], allow_query: bool = True) -> str | None:
    """The token the request presents: the bearer header, else `?token=`."""
    from urllib.parse import parse_qs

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

    line(f"[mcp] listening on http://{host}:{port}")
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
