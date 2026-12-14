"""The remote MCP server: local tools for ChatGPT (issue #18).

These tests drive the server through the official MCP SDK client over its real
Streamable HTTP transport, in process. Nothing here touches chatgpt.com, a
tunnel or the network beyond a loopback socket: the tools run against a
temporary directory.

What they decide is the *tool surface* — the names, descriptions, schemas and
results of `contract.json` → `tools` — plus token authentication. The transport
lines the SDK chooses are documented in `docs/mcp-http.md`.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from chatgpt_use.adapters.mcp import remote
from chatgpt_use.adapters.mcp.remote import (
    READ_ONLY_REFUSAL,
    ToolCatalog,
)
from chatgpt_use.adapters.tools import catalog
from chatgpt_use.adapters.tools.catalog import catalog_for_profile
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode
from chatgpt_use.domain.packets import ToolResult

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
TOOLS = CONTRACT["tools"]


def _catalog(tmp_path: Path, profile: str = "read-only") -> ToolCatalog:
    return ToolCatalog(
        specs=tuple(catalog_for_profile(profile)),
        executor=ToolExecutor(cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True),
        read_only=profile == "read-only",
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    return tmp_path


def _text(result: object) -> str:
    """The first text block of a tool result, which is the only kind we return."""
    content = getattr(result, "content", [])
    assert content, "a tool result carries at least one block"
    block = content[0]
    assert getattr(block, "type", None) == "text", block
    return str(getattr(block, "text", ""))


def _serve(catalog: ToolCatalog) -> ASGIApp:
    """The remote server's ASGI app, backed by `catalog`."""
    return remote.build_app(catalog, host="127.0.0.1", port=0)


class _Host:
    """A loopback port serving one ASGI app for the duration of a test."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.url = ""

    async def __aenter__(self) -> str:
        import uvicorn

        config = uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="error")
        self.server = uvicorn.Server(config)
        # A test has no terminal to handle signals on.
        self.server.install_signal_handlers = lambda: None  # ty: ignore[missing-attribute]
        self.group = anyio.create_task_group()
        await self.group.__aenter__()
        self.group.start_soon(self.server.serve)
        while not self.server.started:
            await anyio.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}/"
        return self.url

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.server.should_exit = True
        # Let uvicorn finish its shutdown before the task group is unwound.
        for _ in range(200):
            if not self.server.started:
                break
            await anyio.sleep(0.01)
        await self.group.__aexit__(exc_type, exc, tb)  # ty: ignore[invalid-argument-type]


def _catalog_of(profile: str):
    """A catalog builder for `_with_client`, pinned to one profile."""
    return lambda workspace: _catalog(workspace, profile)


async def _with_client(catalog: ToolCatalog, body) -> None:
    """Serve `catalog` on a loopback port and hand a session to `body`."""
    async with (
        _Host(_serve(catalog)) as url,
        streamable_http_client(f"{url.rstrip('/')}{remote.MCP_PATH}") as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        await body(session)


def test_the_server_lists_the_contract_catalog(workspace: Path) -> None:
    async def body(session: ClientSession) -> None:
        listed = await session.list_tools()
        assert [tool.name for tool in listed.tools] == [
            tool["name"] for tool in TOOLS["catalog"] if tool["read_only"]
        ]
        by_name = {tool.name: tool for tool in listed.tools}
        for entry in TOOLS["catalog"]:
            if not entry["read_only"]:
                continue
            tool = by_name[entry["name"]]
            assert tool.description == entry["description"]
            assert tool.input_schema == entry["input_schema"]

    anyio.run(_with_client, _catalog(workspace), body)


def test_a_tool_result_is_the_mcp_result_of_the_contract(workspace: Path) -> None:
    """`tools.mcp_result`: one text block, `isError` false on success."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("read_file", {"path": "a.txt"})
        assert result.is_error is False
        assert len(result.content) == 1
        assert result.content[0].type == "text"
        assert _text(result) == "alpha\nbeta\n"

    anyio.run(_with_client, _catalog(workspace), body)


def test_a_tool_error_is_the_mcp_error_of_the_contract(workspace: Path) -> None:
    """An error result carries the tool's own message and `isError` true."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("read_file", {"path": "missing.txt"})
        assert result.is_error is True
        assert "missing.txt" in _text(result)

    anyio.run(_with_client, _catalog(workspace), body)


def test_the_read_only_profile_withholds_a_mutating_tool(workspace: Path) -> None:
    """The refusal is the contract's sentence, not "unknown tool"."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("write_file", {"path": "b.txt", "content": "x"})
        assert result.is_error is True
        assert _text(result) == READ_ONLY_REFUSAL.format(name="write_file")
        assert not (workspace / "b.txt").exists()

    anyio.run(_with_client, _catalog(workspace, "read-only"), body)


def test_the_full_profile_offers_and_runs_a_mutating_tool(workspace: Path) -> None:
    async def body(session: ClientSession) -> None:
        listed = await session.list_tools()
        assert "write_file" in {tool.name for tool in listed.tools}
        result = await session.call_tool("write_file", {"path": "b.txt", "content": "hello"})
        assert result.is_error is False
        assert (workspace / "b.txt").read_text(encoding="utf-8") == "hello"

    anyio.run(_with_client, _catalog(workspace, "full"), body)


def test_an_unknown_tool_is_reported_as_unknown(workspace: Path) -> None:
    async def body(session: ClientSession) -> None:
        result = await session.call_tool("nope", {})
        assert result.is_error is True
        assert "Unknown tool" in _text(result)

    anyio.run(_with_client, _catalog(workspace, "full"), body)


# -- authentication ----------------------------------------------------------


class _StubVerifier:
    """A verifier for the OAuth-mode gate: it knows one token."""

    def __init__(self, token: str) -> None:
        self.token = token

    def accepts(self, presented: str | None, scope: Any = None) -> bool:
        del scope
        return presented == self.token


def test_no_token_configured_accepts_everything(workspace: Path) -> None:
    """`contract.json` → `mcp.http_server.auth.no_token_configured`."""

    async def body(session: ClientSession) -> None:
        listed = await session.list_tools()
        assert listed.tools

    anyio.run(_with_client, _catalog(workspace), body)


async def _no_message() -> Message:
    return {}


def test_the_oauth_gate_refuses_an_unauthenticated_post() -> None:
    """`contract.json` → `mcp.http_server.auth`: 401 plus the -32000 body.

    The gate below is the OAUTH mode's: the bearer is an access token this
    server issued. The token mode uses the framework's own gate.
    """
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []
    sent: list[Message] = []

    async def body(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: Message) -> None:
        sent.append(message)

    gate = TokenGate(body, _StubVerifier("sekret"))
    scope = {"type": "http", "method": "POST", "headers": [], "query_string": b""}
    anyio.run(gate, scope, _no_message, send)

    assert reached == []
    assert sent[0]["status"] == 401
    assert json.loads(sent[1]["body"]) == TokenGate.UNAUTHORIZED


def test_the_oauth_gate_accepts_the_bearer_and_refuses_the_query() -> None:
    """In OAuth mode the bearer is an access token; `?token=` is not one.

    `build_app` builds this gate with `allow_query=False`, and this test
    builds it the same way. The query form belongs to the TOKEN mode, and
    it is `QueryToken` that turns it into a header.
    """
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []

    async def body(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: Message) -> None:
        del message

    gate = TokenGate(body, _StubVerifier("sekret"), allow_query=False)
    scope = {"type": "http", "method": "POST", "headers": [], "query_string": b""}
    anyio.run(gate, {**scope, "headers": [(b"authorization", b"Bearer sekret")]}, _no_message, send)
    anyio.run(gate, {**scope, "query_string": b"token=sekret"}, _no_message, send)
    assert reached == ["served"], "the query form is the token mode's, not the oauth one"


def test_the_sdk_verifier_answers_only_for_a_known_token() -> None:
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

    async def run() -> None:
        verifier = StaticTokenVerifier({"good": {"client_id": "cgu", "scopes": ["mcp"]}})
        accepted = await verifier.verify_token("good")
        assert accepted is not None
        assert accepted.client_id == "cgu"
        assert accepted.scopes == ["mcp"]
        assert await verifier.verify_token("bad") is None

    anyio.run(run)


def test_the_stdio_server_is_a_separate_tool_set() -> None:
    """`agent-mcp` must never gain the local tools (issue #18's hard boundary)."""
    from chatgpt_use.adapters.mcp import server as stdio

    names = set(stdio.ARGUMENTS)
    assert names == {"ask", "status", "resume", "cancel"}
    assert not names & {tool.name for tool in catalog_for_profile("full")}


# -- the gate covers every method that can read or change state --------------


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_the_oauth_gate_guards_every_stateful_method(method: str) -> None:
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []
    sent: list[Message] = []

    async def body(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: Message) -> None:
        sent.append(message)

    gate = TokenGate(body, _StubVerifier("sekret"))
    scope = {"type": "http", "method": method, "headers": [], "query_string": b""}
    anyio.run(gate, scope, _no_message, send)
    assert reached == [], method
    assert sent[0]["status"] == 401


def test_the_oauth_gate_lets_a_cors_preflight_through() -> None:
    """`OPTIONS` carries no data; blocking it breaks clients for nothing."""
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []

    async def body(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: Message) -> None:
        del message

    gate = TokenGate(body, _StubVerifier("sekret"))
    scope = {"type": "http", "method": "OPTIONS", "headers": [], "query_string": b""}
    anyio.run(gate, scope, _no_message, send)
    assert reached == ["served"]


def test_the_query_token_form_is_read_through_a_percent_encoded_url() -> None:
    """A connector URL-encodes the token; the query form has to undo that.

    This is the TOKEN mode's form, and `QueryToken` is the piece that turns
    it into the bearer header the framework's gate reads.
    """
    from chatgpt_use.adapters.mcp.remote import QueryToken

    reached: list[list[tuple[bytes, bytes]]] = []

    async def body(scope: Scope, receive: Receive, send: Send) -> None:
        del receive, send
        reached.append(scope["headers"])

    async def send(message: Message) -> None:
        del message

    gate = QueryToken(body, "a b+c")
    scope = {
        "type": "http",
        "method": "POST",
        "headers": [],
        "query_string": b"token=a%20b%2Bc",
    }
    anyio.run(gate, scope, _no_message, send)
    # The query token became the bearer header the framework's gate reads.
    assert reached == [[(b"authorization", b"Bearer a b+c")]]


def test_an_error_result_carries_the_text_in_both_views() -> None:
    """`content` and `structuredContent` stay one object, not two formats."""
    from chatgpt_use.adapters.mcp.remote import _result

    failed = _result("boom", is_error=True)
    assert failed.is_error is True
    assert _text(failed) == "boom"
    assert failed.structured_content == {"content": "boom", "isError": True}

    ok = _result("", is_error=False)
    assert ok.is_error is False
    assert _text(ok) == ""
    assert ok.structured_content == {"content": "", "isError": False}


def test_a_unicode_result_survives_the_serialisation() -> None:
    from chatgpt_use.adapters.mcp.remote import _result

    text = "привет — 日本語 — emoji 🎉"
    result = _result(text, is_error=False)
    assert _text(result) == text
    assert result.structured_content is not None
    assert result.structured_content["content"] == text


# -- P2-17: the body limit and the cap on concurrent calls -------------------
#
# Both are the server's own ASGI layer, and both are decided against the
# contract: `mcp.http_server.limits`. Neither can be left to the SDK, because
# the SDK parses the body before any of our code sees it, and it will happily
# start every call it is handed.


def test_the_body_limit_and_the_call_cap_are_the_contract() -> None:
    """`contract.json` → `mcp.http_server.limits`."""
    limits = CONTRACT["mcp"]["http_server"]["limits"]
    assert limits["max_body_bytes"] == remote.MAX_BODY_BYTES
    assert limits["max_concurrent_tool_calls"] == remote.MAX_CONCURRENT_TOOL_CALLS
    assert limits["max_concurrent_bodies"] == remote.MAX_CONCURRENT_BODIES
    codes = CONTRACT["mcp"]["http_server"]["status_codes"]
    assert codes["body_too_large"] == 400
    assert codes["too_many_requests"] == 429


def test_an_argument_ceiling_is_advertised_and_enforced_from_one_table() -> None:
    """The schema's `maxLength` and the tool's own check are the same number."""
    limits = catalog.ARG_LIMITS
    assert limits, "the ceiling table is not empty"
    for (tool, prop), limit in limits.items():
        spec = catalog.tool_spec(tool)
        assert spec is not None, tool
        assert spec.input_schema["properties"][prop]["maxLength"] == limit, (tool, prop)


def test_the_contract_advertises_the_same_argument_ceilings() -> None:
    """`contract.json` → `tools.catalog`: the advertised schema is the table."""
    advertised = {
        (tool["name"], prop): schema["maxLength"]
        for tool in TOOLS["catalog"]
        for prop, schema in tool["input_schema"]["properties"].items()
        if "maxLength" in schema
    }
    assert advertised == catalog.ARG_LIMITS


def test_a_string_argument_over_its_ceiling_is_refused_before_anything_runs(
    tmp_path: Path,
) -> None:
    executor = ToolExecutor(cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True)
    limit = catalog.ARG_LIMITS[("bash", "command")]
    marker = tmp_path / "ran"
    result = executor.execute("bash", {"command": f"touch {marker}\n#" + "x" * limit})
    assert result.ok is False
    # The ceiling is the schema's, so the refusal names the same number …
    assert str(limit) in result.content
    # … and the refusal does NOT quote the argument it refuses. A validator
    # echoes the value by default, which would turn a refusal of a 100 KB
    # argument into a 100 KB answer.
    assert len(result.content) < 200, result.content
    assert "xxxxx" not in result.content
    # Nothing ran.
    assert not marker.exists()


def test_an_over_limit_body_is_refused_while_it_streams() -> None:
    """A chunked body has no `Content-Length`; the limit is on the bytes."""
    served: list[int] = []
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        served.append(len(body))

    async def send(message: Message) -> None:
        sent.append(message)

    half = remote.MAX_BODY_BYTES // 2 + 10
    pending = [
        {"type": "http.request", "body": b"x" * half, "more_body": True},
        {"type": "http.request", "body": b"x" * half, "more_body": True},
        {"type": "http.request", "body": b"x" * half, "more_body": False},
    ]

    async def receive() -> Message:
        return pending.pop(0)

    anyio.run(remote.BodyLimit(app), {"type": "http", "method": "POST"}, receive, send)

    # The app never ran, and the third chunk was never even read.
    assert served == []
    assert pending == [{"type": "http.request", "body": b"x" * half, "more_body": False}]
    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"]) == remote.BodyLimit.TOO_LARGE
    assert json.loads(sent[1]["body"])["error"]["code"] == -32600


def test_a_body_that_fits_is_replayed_to_the_app_whole() -> None:
    """The middleware buffers a body, so it has to hand back the same bytes."""
    served: list[bytes] = []
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        served.append(body)

    async def send(message: Message) -> None:
        sent.append(message)

    pending = [
        {"type": "http.request", "body": b'{"jsonrpc":"2.0",', "more_body": True},
        {"type": "http.request", "body": b'"method":"tools/list"}', "more_body": False},
    ]

    async def receive() -> Message:
        return pending.pop(0)

    anyio.run(remote.BodyLimit(app), {"type": "http", "method": "POST"}, receive, send)
    assert served == [b'{"jsonrpc":"2.0","method":"tools/list"}']
    assert sent == []


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_a_method_without_a_body_is_not_measured(method: str) -> None:
    passed: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        passed.append("served")

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        del message

    anyio.run(remote.BodyLimit(app), {"type": "http", "method": method}, receive, send)
    assert passed == ["served"]


def test_a_disconnect_before_the_body_ends_answers_nothing() -> None:
    """A client that goes away must not be answered with a refusal it caused."""
    served: list[str] = []
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        served.append("served")

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    anyio.run(remote.BodyLimit(app), {"type": "http", "method": "POST"}, receive, send)
    assert served == []
    assert sent == []


def test_the_concurrent_calls_are_capped_and_queue_rather_than_fail(tmp_path: Path) -> None:
    """A call over the cap waits for a slot; it is never an error."""
    running = [0]
    peak = [0]

    class _Counting:
        def close(self) -> bool:
            """The fake owns nothing, so closing it always succeeds."""
            return True

        def execute(
            self,
            name: str,
            arguments: dict[str, Any],
            *,
            call_id: str = "",
            cancelled: Any = None,
        ) -> Any:
            del arguments, cancelled
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            try:
                time.sleep(0.05)
            finally:
                running[0] -= 1
            return ToolResult(id=call_id, ok=True, content=name)

    cap = 2
    server_catalog = ToolCatalog(
        specs=tuple(catalog_for_profile("read-only")),
        executor=_Counting(),
        read_only=True,
    )
    created = remote.create_server(server_catalog, max_concurrent_calls=cap)

    async def run() -> list[Any]:
        return await asyncio.gather(
            *(created.call_tool("read_file", {"path": "a.txt"}) for _ in range(10))
        )

    results = asyncio.run(run())
    assert len(results) == 10
    assert all(result.is_error is False for result in results)
    assert peak[0] == cap, f"the cap was {cap}, the peak was {peak[0]}"


# -- P2-18: the query-token risk is documented, not hidden -------------------


def test_the_query_token_risk_is_written_down_honestly() -> None:
    """The docs must not sell `access_log=False` as protection for `?token=`.

    A reviewer reads this file to decide whether the risk is understood. The
    claims the implementation can keep are asserted here; the ones it cannot
    are asserted to be absent.
    """
    doc = (ROOT / "docs" / "mcp-http.md").read_text(encoding="utf-8")
    # The leak surfaces are named, because they are the ones an operator owns.
    assert "browser" in doc and "history" in doc
    assert "Cloudflare Tunnel" in doc
    # And the mitigation that actually works is the one stated.
    assert "Authorization: Bearer" in doc
    assert "rotate" in doc.lower()
    # The honest reading of the uvicorn setting.
    assert "protects uvicorn's log and nothing else" in doc
    # It must not claim the problem is solved.
    for overclaim in ("prevents the token from leaking", "cannot leak", "fully protects"):
        assert overclaim not in doc


def test_the_redaction_filter_covers_only_this_process() -> None:
    """The filter is real, and its own docstring states its scope."""
    import logging

    from chatgpt_use.adapters.mcp.remote import _install_token_redaction

    logger = logging.getLogger("uvicorn.error")
    _install_token_redaction("super-secret-token")
    record = logging.LogRecord(
        "uvicorn.error", 30, __file__, 1, "GET /?token=super-secret-token 401", (), None
    )
    for installed in logger.filters:
        installed.filter(record)  # ty: ignore[missing-union-attribute]
    assert "super-secret-token" not in record.getMessage()
    assert "<redacted>" in record.getMessage()

    assert _install_token_redaction.__doc__ is not None
    assert "IN-PROCESS" in _install_token_redaction.__doc__
    assert "nothing in this module can reach it" in _install_token_redaction.__doc__


# -- fourth review: the ASGI layer must bound CONCURRENT bodies (R1-5) ------
#
# The tool-call cap lives inside the handler, which `BodyLimit` only reaches
# after it has read and buffered the body. So `max_concurrent_tool_calls` said
# nothing about how much request memory was in flight: N clients could each
# hold a body and wait.


def test_a_request_that_waits_for_a_slot_never_reads_its_body() -> None:
    """A waiting request holds no body: it has not read it.

    The slot is taken BEFORE the body is read, so a request that waits for one
    keeps nothing in memory. That is what makes the limit a bound on the
    bodies the server holds, and not a bound on the number of callers waiting
    (review round 4).
    """
    reads: list[str] = []
    served: list[str] = []
    release = anyio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        served.append("served")
        await release.wait()

    async def receive() -> Message:
        reads.append("read")
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: Message) -> None:
        del message

    async def both() -> None:
        limit = remote.BodyLimit(app, max_concurrent=1)
        scope = {"type": "http", "method": "POST"}
        async with anyio.create_task_group() as group:
            group.start_soon(limit, scope, receive, send)
            await anyio.sleep(0.05)
            # The first request is inside the app and holds the only slot.
            assert reads == ["read"]
            group.start_soon(limit, scope, receive, send)
            await anyio.sleep(0.05)
            # The second one waits for the slot, so its body was never read.
            assert reads == ["read"]
            release.set()

    anyio.run(both)
    assert served == ["served", "served"]


def test_the_queue_of_waiting_requests_is_bounded() -> None:
    """Past the bound the server answers instead of queueing without end."""
    sent: list[Message] = []
    release = anyio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        await release.wait()

    async def receive() -> Message:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    async def both() -> None:
        limit = remote.BodyLimit(app, max_concurrent=1)
        scope = {"type": "http", "method": "POST"}
        async with anyio.create_task_group() as group:
            group.start_soon(limit, scope, receive, send)
            await anyio.sleep(0.05)
            group.start_soon(limit, scope, receive, send)
            await anyio.sleep(0.05)
            # One request holds the slot, one waits for it: the queue is full.
            group.start_soon(limit, scope, receive, send)
            await anyio.sleep(0.05)
            release.set()

    anyio.run(both)
    refusals = [
        index
        for index, message in enumerate(sent)
        if message["type"] == "http.response.start" and message["status"] == 429
    ]
    assert len(refusals) == 1, sent
    body = json.loads(sent[refusals[0] + 1]["body"])
    assert body["error"]["code"] == -32000


def test_a_finished_request_releases_its_slot() -> None:
    """The slot is what the limit is checked against, so it must come back.

    It comes back when the request is ANSWERED, not when the body is read:
    the body is alive until then, and the slot is what bounds the bodies.
    """
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        while True:
            message = await receive()
            if not message.get("more_body"):
                break

    async def send(message: Message) -> None:
        sent.append(message)

    pending = [{"type": "http.request", "body": b"{}", "more_body": False}]

    async def receive() -> Message:
        return pending.pop(0)

    limit = remote.BodyLimit(app, max_concurrent=1)
    anyio.run(limit, {"type": "http", "method": "POST"}, receive, send)
    assert limit._slots.borrowed_tokens == 0


def test_a_failing_body_read_still_releases_its_slot() -> None:
    """A disconnect is the common case; leaking a slot would jam the server."""
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        await receive()

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    limit = remote.BodyLimit(app, max_concurrent=1)
    anyio.run(limit, {"type": "http", "method": "POST"}, receive, send)
    assert limit._slots.borrowed_tokens == 0
    assert sent == []


def test_the_two_limits_are_separate_numbers() -> None:
    """A call cap and a body cap answer different questions (review R1-5)."""
    assert remote.MAX_CONCURRENT_BODIES > 0
    assert remote.MAX_BODY_BYTES > 0
    # One body slot per call slot, so an accepted request is never starved.
    assert remote.MAX_CONCURRENT_BODIES >= remote.MAX_CONCURRENT_TOOL_CALLS


# -- fifth review: the OAUTH gate is OUTSIDE the body reader (P1-2) ---------
#
# Wrapping the other way round meant an unauthenticated POST had its body read
# and buffered BEFORE the token was checked, so a client with no token could
# hold every body slot and keep legitimate callers out. These tests decide the
# order and the ASGI request lifecycle around it — in OAUTH mode, which is the
# mode whose gate is ours. The TOKEN mode's gate is the framework's, and it is
# decided by the real stack further down (see the P1 section).


def _oauth_gate_stack(served: list[str]) -> Any:
    """TokenGate outside BodyLimit, as the OAUTH mode builds it."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        served.append(body.decode())

    return remote.TokenGate(remote.BodyLimit(app), _StubVerifier("ok"))


def test_the_oauth_gate_refuses_an_unauthenticated_post_without_reading_its_body() -> None:
    """The finding, in OAUTH mode: the body was buffered before the token."""
    served: list[str] = []
    sent: list[Message] = []
    reads: list[int] = []

    stack = _oauth_gate_stack(served)

    async def receive() -> Message:
        reads.append(1)
        return {"type": "http.request", "body": b"x" * 4096, "more_body": True}

    async def send(message: Message) -> None:
        sent.append(message)

    anyio.run(stack, {"type": "http", "method": "POST", "headers": []}, receive, send)
    assert sent[0]["status"] == 401
    assert served == []
    assert reads == [], "an unauthorised body was read"


def test_the_oauth_gate_lets_an_authenticated_post_reach_the_tool() -> None:
    """The gate is in front of the body reader, not in the way of the client."""
    served: list[str] = []
    sent: list[Message] = []
    stack = _oauth_gate_stack(served)
    pending = [{"type": "http.request", "body": b'{"a":1}', "more_body": False}]

    async def receive() -> Message:
        return pending.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    anyio.run(
        stack,
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"authorization", b"Bearer ok")],
        },
        receive,
        send,
    )
    assert served == ['{"a":1}']
    assert sent == []


def test_a_slow_body_is_refused_when_its_deadline_expires() -> None:
    """A client that dribbles cannot hold a slot for ever."""
    served: list[str] = []
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        served.append("served")

    limit = remote.BodyLimit(app, read_timeout=0.05)
    received = [0]

    async def receive() -> Message:
        received[0] += 1
        await anyio.sleep(0.05)
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def send(message: Message) -> None:
        sent.append(message)

    anyio.run(limit, {"type": "http", "method": "POST"}, receive, send)
    assert served == []
    assert sent[0]["status"] == 408
    assert json.loads(sent[1]["body"])["error"]["code"] == -32000
    assert received[0] <= 3, "the deadline did not stop the read"
    assert limit._slots.borrowed_tokens == 0, "the slot came back after the timeout"


def test_a_disconnect_mid_body_answers_nothing_and_frees_the_slot() -> None:
    served: list[str] = []
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive, send
        served.append("served")

    limit = remote.BodyLimit(app)
    pending = [
        {"type": "http.request", "body": b"x", "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        return pending.pop(0)

    async def send(message: Message) -> None:
        sent.append(message)

    anyio.run(limit, {"type": "http", "method": "POST"}, receive, send)
    assert served == []
    assert sent == []
    assert limit._slots.borrowed_tokens == 0, "a disconnect leaked its body slot"


def test_a_replayed_body_reports_a_later_disconnect_rather_than_ending() -> None:
    """After the body is spent, `receive()` must still see the disconnect."""
    seen: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        first = await receive()
        seen.append(first["type"])
        second = await receive()
        seen.append(second["type"])

    limit = remote.BodyLimit(app)
    pending = [
        {"type": "http.request", "body": b"{}", "more_body": False},
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        return pending.pop(0)

    async def send(message: Message) -> None:
        del message

    anyio.run(limit, {"type": "http", "method": "POST"}, receive, send)
    assert seen == ["http.request", "http.disconnect"]
    assert limit._slots.borrowed_tokens == 0


# -- P1: the REAL token stack checks the token BEFORE the body reader -------
#
# The OAuth mode's gate is ours and sits in front of BodyLimit. The token
# mode's gate is the framework's, and it lives INSIDE the transport — so
# BodyLimit, which wraps the transport, read the body of a POST before the
# token was looked at. A client with no token could then take every body slot
# and hold it with a body that dribbles, and keep legitimate callers out: a
# request that is refused still spent a slot. These tests drive the real
# build_app, not a hand-built stack.


def _post_scope(headers: list[tuple[bytes, bytes]] | None = None, query: bytes = b"") -> Scope:
    """The scope of a POST to the MCP route."""
    return {
        "type": "http",
        "method": "POST",
        "path": remote.MCP_PATH,
        "headers": headers or [],
        "query_string": query,
    }


def _answered_without_a_body_read(app: ASGIApp, scope: Scope) -> list[Message]:
    """Drive the app with a body it must not read, and return what it said."""
    reads: list[int] = []
    sent: list[Message] = []

    async def receive() -> Message:
        reads.append(1)
        return {"type": "http.request", "body": b"x" * 4096, "more_body": True}

    async def send(message: Message) -> None:
        sent.append(message)

    anyio.run(app, scope, receive, send)
    assert reads == [], "the body of an answered request was read"
    return sent


def test_the_token_mode_refuses_a_post_without_reading_its_body(tmp_path: Path) -> None:
    """The finding, on the real stack: the body was read before the token."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    sent = _answered_without_a_body_read(app, _post_scope())

    assert sent[0]["status"] == 401
    # The framework's answer for a missing token: an empty body and a
    # challenge (contract.json -> mcp.http_server.auth.unauthorized_body).
    assert sent[1]["body"] == b""
    assert dict(sent[0]["headers"])[b"www-authenticate"] == b"Bearer"


def test_the_token_mode_refuses_a_wrong_bearer_without_reading_its_body(
    tmp_path: Path,
) -> None:
    """A token that is presented and refused is refused before the body."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    sent = _answered_without_a_body_read(app, _post_scope([(b"authorization", b"Bearer nope")]))

    assert sent[0]["status"] == 401
    assert json.loads(sent[1]["body"])["error"] == "invalid_token"


def test_the_token_mode_refuses_a_wrong_query_token_without_reading_its_body(
    tmp_path: Path,
) -> None:
    """The query form of the token is the gate's business too."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    sent = _answered_without_a_body_read(app, _post_scope(query=b"token=nope"))

    assert sent[0]["status"] == 401


#: The headers an MCP client sends, and the handshake it sends first.
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
INITIALIZE = json.dumps(
    {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "contract-probe", "version": "1"},
        },
    }
).encode()


async def _answer(stream: Any) -> tuple[int, dict[str, str], bytes]:
    """Read one HTTP answer off a socket."""
    raw = b""
    while b"\r\n\r\n" not in raw:
        chunk = await stream.receive(4096)
        if not chunk:
            break
        raw += chunk
    head, _, rest = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    length = headers.get("content-length")
    while length is None or len(rest) < int(length):
        chunk = await stream.receive(4096)
        if not chunk:
            break
        rest += chunk
    return status, headers, rest[: int(length)] if length is not None else rest


async def _post(
    url: str, path: str, body: bytes, headers: dict[str, str]
) -> tuple[int, dict[str, str], bytes]:
    """One POST, over a real socket."""
    parsed = urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    stream = await anyio.connect_tcp(host, port)
    try:
        request = f"POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Length: {len(body)}\r\n"
        request += "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        await stream.send((request + "\r\n").encode("latin-1") + body)
        with anyio.fail_after(10):
            return await _answer(stream)
    finally:
        await stream.aclose()


async def _post_without_its_body(
    url: str, headers: dict[str, str], path: str = remote.MCP_PATH
) -> int:
    """The head of a POST, and no body at all.

    The server answers only if it never waits for the body: a body that never
    arrives cannot be waited for, so the answer proves the body was not read.
    """
    parsed = urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    stream = await anyio.connect_tcp(host, port)
    try:
        request = f"POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Length: 4096\r\n"
        request += "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        await stream.send((request + "\r\n").encode("latin-1"))
        with anyio.fail_after(10):
            status, _, _ = await _answer(stream)
        return status
    finally:
        await stream.aclose()


def test_the_token_mode_lets_the_right_bearer_through(tmp_path: Path) -> None:
    """The gate is in front of the body reader, not in the way of the client."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    async def run() -> None:
        async with _Host(app) as url:
            status, _, _ = await _post(
                url,
                remote.MCP_PATH,
                INITIALIZE,
                {"authorization": "Bearer s3cret", **HEADERS},
            )
            assert status == 200

    anyio.run(run)


def test_the_token_mode_lets_the_right_query_token_through(tmp_path: Path) -> None:
    """The query form of the token is turned into the bearer and accepted."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    async def run() -> None:
        async with _Host(app) as url:
            status, _, _ = await _post(
                url, f"{remote.MCP_PATH}?token=s3cret", INITIALIZE, dict(HEADERS)
            )
            assert status == 200

    anyio.run(run)


def test_unauthorised_posts_do_not_take_the_body_slots(tmp_path: Path) -> None:
    """A refused token must not spend a body slot: the slots are the DoS."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    async def run() -> None:
        async with _Host(app) as url:
            answers: list[int] = []

            async def slow_post() -> None:
                answers.append(await _post_without_its_body(url, {}))

            async with anyio.create_task_group() as group:
                for _ in range(remote.MAX_CONCURRENT_BODIES):
                    group.start_soon(slow_post)
                # Let them arrive: the point is that they are IN FLIGHT while a
                # legitimate client asks for a slot.
                await anyio.sleep(0.3)
                status, _, _ = await _post(
                    url,
                    remote.MCP_PATH,
                    INITIALIZE,
                    {"authorization": "Bearer s3cret", **HEADERS},
                )
                assert status == 200
            assert answers == [401] * remote.MAX_CONCURRENT_BODIES

    anyio.run(run)


# -- P1 (round two): the body slots are the MCP route's, not every path's --
#
# The token gate answers for `/mcp` only, and `BodyLimit` measured EVERY
# POST. So a POST to any other path skipped the gate, took a body slot and
# read its body: a client with no token could hold every slot with slow POSTs
# to a path that does not exist, and keep legitimate callers out of `/mcp`.
# The limit is now on the bodies of the MCP route — another path goes to the
# router unread, and takes no slot.


def test_a_post_to_an_unknown_path_is_answered_without_reading_its_body(
    tmp_path: Path,
) -> None:
    """The body of a path nobody serves is the router's business."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    sent = _answered_without_a_body_read(app, {**_post_scope(), "path": "/anything"})

    # The router's answer: the plain-text Not Found of the contract.
    assert sent[0]["status"] == 404


def test_slow_posts_to_an_unknown_path_do_not_hold_the_mcp_route(tmp_path: Path) -> None:
    """The DoS, closed: the slots of `/mcp` are not reachable by another url."""
    app = remote.build_app(_catalog(tmp_path), token="s3cret")

    async def run() -> None:
        async with _Host(app) as url:
            answers: list[int] = []

            async def slow_post() -> None:
                answers.append(await _post_without_its_body(url, {}, path="/anything"))

            async with anyio.create_task_group() as group:
                for _ in range(remote.MAX_CONCURRENT_BODIES):
                    group.start_soon(slow_post)
                # Let them arrive: the point is that they are IN FLIGHT while a
                # legitimate client asks for a slot.
                await anyio.sleep(0.3)
                started = time.monotonic()
                status, _, _ = await _post(
                    url,
                    remote.MCP_PATH,
                    INITIALIZE,
                    {"authorization": "Bearer s3cret", **HEADERS},
                )
                assert status == 200
                # It did not wait for a slot: the slots were never taken.
                assert time.monotonic() - started < 5.0
            assert answers == [404] * remote.MAX_CONCURRENT_BODIES

    anyio.run(run)


def test_the_oauth_mode_answers_an_unauthenticated_post_with_its_own_401(
    tmp_path: Path,
) -> None:
    """OAuth mode is untouched: its gate is outside, and its answer is its.

    The gate refuses a POST without a token on every path — that is the OAuth
    mode's behaviour, and the body-limit change does not touch it.
    """
    app = remote.build_app(_catalog(tmp_path), oauth=remote.OAuthServer("sekret"))

    sent = _answered_without_a_body_read(app, {**_post_scope(), "path": "/anything"})

    assert sent[0]["status"] == 401
    assert json.loads(sent[1]["body"]) == remote.TokenGate.UNAUTHORIZED


# -- P2: the MCP contract, pinned through a real MCP client ----------------
#
# The move to FastMCP changed what a client SEES: what an optional argument
# the caller left out is answered with, what an explicit null does, what an
# argument of the wrong type does, and what the answer to a call the
# framework refused looks like. The wire tests decide the bytes; these decide
# the contract as a CLIENT reads it, through the SDK's own client.


async def _with_handshake(catalog: ToolCatalog, body) -> None:
    """Serve `catalog` and hand the session AND the handshake to `body`."""
    async with (
        _Host(_serve(catalog)) as url,
        streamable_http_client(f"{url.rstrip('/')}{remote.MCP_PATH}") as (read, write),
        ClientSession(read, write) as session,
    ):
        handshake = await session.initialize()
        await body(session, handshake)


def test_the_handshake_is_the_contract_handshake(workspace: Path) -> None:
    """`mcp.http_server.methods.initialize`: the server, the capabilities
    and the negotiated version, as a client reads them."""
    expected = CONTRACT["mcp"]["http_server"]["methods"]["initialize"]["result"]
    versions = CONTRACT["mcp"]["stdio_server"]["protocol_versions"]

    async def body(session: ClientSession, handshake: Any) -> None:
        del session
        assert handshake.server_info.name == expected["serverInfo"]["name"]
        assert handshake.server_info.version == expected["serverInfo"]["version"]
        # The version is negotiated: the client's when the server speaks it,
        # the server's own latest otherwise. Either way it is one the
        # contract names.
        assert handshake.protocol_version in versions
        assert handshake.capabilities.tools.list_changed is True
        assert handshake.capabilities.prompts.list_changed is True
        assert handshake.capabilities.resources.list_changed is True
        assert handshake.capabilities.resources.subscribe is False

    anyio.run(_with_handshake, _catalog(workspace), body)


def test_an_optional_argument_the_caller_left_out_takes_its_default(workspace: Path) -> None:
    """A missing optional argument is not a null: the default is used."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("read_file", {"path": "a.txt"})
        assert result.is_error is False
        assert _text(result) == "alpha\nbeta\n"
        assert result.structured_content == {"content": "alpha\nbeta\n", "isError": False}

    anyio.run(_with_client, _catalog(workspace), body)


def test_an_explicit_null_optional_argument_is_a_tool_error(workspace: Path) -> None:
    """`mcp.http_server.methods.tools/call.invalid_arguments`: the framework
    validates the arguments, and its answer is a TOOL error — with no
    `structuredContent`, because the answer is the framework's."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("read_file", {"path": "a.txt", "limit": None})
        assert result.is_error is True
        assert "limit" in _text(result)
        assert result.structured_content is None

    anyio.run(_with_client, _catalog(workspace), body)


def test_an_argument_of_the_wrong_type_is_a_tool_error(workspace: Path) -> None:
    """A string where the schema says an integer is a tool error too."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("read_file", {"path": "a.txt", "limit": "many"})
        assert result.is_error is True
        assert "limit" in _text(result)
        assert result.structured_content is None

    anyio.run(_with_client, _catalog(workspace), body)


def test_a_missing_required_argument_is_a_tool_error(workspace: Path) -> None:
    """The required argument is required: the call is refused, not run."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("read_file", {})
        assert result.is_error is True
        assert "path" in _text(result)
        assert result.structured_content is None

    anyio.run(_with_client, _catalog(workspace), body)


def test_an_unknown_tool_is_a_tool_error_without_the_structured_view(workspace: Path) -> None:
    """The framework's answer to a tool nobody serves: a tool error."""

    async def body(session: ClientSession) -> None:
        result = await session.call_tool("nope", {})
        assert result.is_error is True
        assert "Unknown tool" in _text(result)
        assert result.structured_content is None

    anyio.run(_with_client, _catalog(workspace), body)
