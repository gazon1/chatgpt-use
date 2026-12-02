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

import hmac
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Protocol

import anyio
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.lowlevel import Server
from mcp.types import (
    CallToolResult,
    ListToolsResult,
    RequestParams,
    TextContent,
    Tool,
)

from ...domain.enums import PermissionMode
from ...domain.packets import ToolResult, ToolSpec

__all__ = [
    "READ_ONLY_REFUSAL",
    "BearerVerifier",
    "ToolCatalog",
    "create_server",
    "run",
    "serve_http",
]

#: `contract.json` → `mcp.http_server.methods.tools/call.read_only_refusal`:
#: what a mutating tool answers under the read-only profile.
READ_ONLY_REFUSAL = (
    "tool '{name}' is disabled: this MCP server runs in the read-only profile "
    "(read_file/list_dir/grep only). Restart with --profile full on a trusted, "
    "non-exposed setup to enable write_file/bash."
)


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
    """What runs a tool: the local tools, injected by the composition root."""

    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> ToolResult: ...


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
    #: Every tool the full profile has, so the read-only refusal can tell
    #: "withheld by the profile" apart from "not a tool at all".
    all_tool_names: frozenset[str] = frozenset()


def create_server(
    catalog: ToolCatalog,
    *,
    name: str = "chatgpt-use",
    version: str = "0.0.1",
) -> Server[Any]:
    """The SDK server, with the contract's tool surface.

    The SDK owns the protocol; the catalog, the read-only refusal and the shape
    of a result are the contract's.
    """
    exposed = {spec.name for spec in catalog.specs}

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
            raise ValueError("tools/call: missing required param 'name'")
        if name not in exposed:
            # A tool the read-only profile withholds answers with the
            # contract's refusal rather than "unknown tool": the model asked
            # for something real that this server is configured not to offer.
            if catalog.read_only and name in catalog.all_tool_names:
                return _result(READ_ONLY_REFUSAL.format(name=name), is_error=True)
            return _result(f"tools/call: unknown tool '{name}'", is_error=True)
        arguments = params.arguments or {}
        result = await anyio.to_thread.run_sync(
            lambda: catalog.executor.execute(name, dict(arguments))
        )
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

    def accepts(self, presented: str | None) -> bool:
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


def serve_http(
    catalog: ToolCatalog,
    *,
    host: str,
    port: int,
    verifier: TokenVerifier | None = None,
    resource_url: str | None = None,
    issuer_url: str | None = None,
    token: str | None = None,
) -> None:
    """Serve the tools over the SDK's Streamable HTTP transport.

    Without `verifier`, the server is open (the contract's "no token
    configured" case). With one, the SDK's bearer middleware gates every
    request, including the OAuth-issued access tokens.
    """
    import uvicorn
    from mcp.server.auth.settings import AuthSettings

    server = create_server(catalog)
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
        auth=auth,
        token_verifier=verifier,
        host=host,
    )
    if token is not None:
        # Token mode: the contract's own gate. The SDK's bearer middleware is
        # the OAuth path (`?token=` is not part of it), and the contract fixes
        # both the header and the query form plus the -32000 body.
        app = TokenGate(app, BearerVerifier(token))
    _install_token_redaction(token)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        # No access log: every line of it is a request, and a request may
        # carry `?token=` from a connector that cannot send a header. The
        # startup lines on stderr are ours and carry no secret.
        access_log=False,
    )


def _install_token_redaction(token: str | None) -> None:
    """Make sure the token cannot surface through any logger that stays on.

    `access_log=False` covers uvicorn's own logging, but a 401 from the gate, an
    error traceback or a third-party logger could still quote a URL. Redacting
    the literal secret at the logging filter is the belt to that brace.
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

    def __init__(self, app: object, verifier: BearerVerifier) -> None:
        self.app = app
        self.verifier = verifier

    #: The methods that can read or change state on the Streamable HTTP
    #: transport: `POST` (JSON-RPC), `GET` (the server-to-client SSE stream) and
    #: `DELETE` (session teardown). `OPTIONS` is a CORS preflight and carries no
    #: data, so it passes unauthenticated — blocking it would break browsers
    #: without protecting anything.
    GUARDED = frozenset({"POST", "GET", "DELETE"})

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        is_http = scope.get("type") == "http"
        guarded = is_http and scope.get("method") in self.GUARDED
        if guarded and not self.verifier.accepts(_presented(scope)):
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


def _presented(scope: Mapping[str, Any]) -> str | None:
    """The token the request presents: the bearer header, else `?token=`."""
    from urllib.parse import parse_qs

    for name, value in scope.get("headers") or ():
        if name.lower() == b"authorization":
            text = value.decode("latin-1")
            if text.lower().startswith("bearer "):
                return text[len("bearer ") :].strip()
            return None
    query = scope.get("query_string") or b""
    values = parse_qs(query.decode("latin-1")).get("token")
    return values[0] if values else None


def run(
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
) -> None:
    """`chatgpt-use mcp`: announce, then serve until stopped."""
    _announce(host, port, cwd, profile, permission_mode, token, skills_label, bash_timeout)
    serve_http(catalog, host=host, port=port, token=token)


def _announce(
    host: str,
    port: int,
    cwd: Path,
    profile: str,
    permission_mode: PermissionMode,
    token: str | None,
    skills_label: str,
    bash_timeout: int = 0,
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
        if permission_mode is PermissionMode.dangerous:
            line(
                "[mcp] WARNING: --permission-mode dangerous → UNRESTRICTED shell. Anyone with "
                "the URL + token gets a terminal on this machine. Keep the token secret; "
                "prefer not tunneling."
            )
        else:
            line(f"[mcp] bash gating: --permission-mode {permission_mode.value}")
    line(f"[mcp] skills: {skills_label}")
    line(
        "[mcp] auth: Bearer token required"
        if token
        else "[mcp] auth: NONE — consider --token when tunneling"
    )
    line(f"[mcp] tunnel hint: expose with  cloudflared tunnel --url http://{host}:{port}")
