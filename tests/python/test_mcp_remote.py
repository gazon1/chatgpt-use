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

import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from chatgpt_use.adapters.mcp.remote import (
    READ_ONLY_REFUSAL,
    BearerVerifier,
    StaticTokenVerifier,
    ToolCatalog,
    create_server,
)
from chatgpt_use.adapters.tools.catalog import catalog_for_profile
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode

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


def _serve(catalog: ToolCatalog) -> object:
    """The SDK's Streamable HTTP app, backed by `catalog`."""
    server = create_server(catalog)
    return server.streamable_http_app(
        streamable_http_path="/", json_response=True, stateless_http=True
    )


class _Host:
    """A loopback port serving one ASGI app for the duration of a test."""

    def __init__(self, app: object) -> None:
        self.app = app
        self.url = ""

    async def __aenter__(self) -> str:
        import uvicorn

        config = uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="error")  # type: ignore[arg-type]
        self.server = uvicorn.Server(config)
        # A test has no terminal to handle signals on.
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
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
        await self.group.__aexit__(exc_type, exc, tb)  # type: ignore[arg-type]


def _catalog_of(profile: str):
    """A catalog builder for `_with_client`, pinned to one profile."""
    return lambda workspace: _catalog(workspace, profile)


async def _with_client(catalog: ToolCatalog, body) -> None:
    """Serve `catalog` on a loopback port and hand a session to `body`."""
    async with (
        _Host(_serve(catalog)) as url,
        streamable_http_client(url) as (read, write),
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
        assert "unknown tool 'nope'" in _text(result)

    anyio.run(_with_client, _catalog(workspace, "full"), body)


# -- authentication ----------------------------------------------------------


def test_the_token_verifier_accepts_only_the_shared_secret() -> None:
    verifier = BearerVerifier("s3cret")
    assert verifier.accepts("s3cret") is True
    assert verifier.accepts("wrong") is False
    assert verifier.accepts(None) is False


def test_no_token_configured_accepts_everything() -> None:
    """`contract.json` → `mcp.http_server.auth.no_token_configured`."""
    assert BearerVerifier(None).accepts(None) is True
    assert BearerVerifier(None).accepts("anything") is True


async def _no_message() -> dict[str, Any]:
    return {}


def test_the_token_gate_refuses_an_unauthenticated_post() -> None:
    """`contract.json` → `mcp.http_server.auth`: 401 plus the -32000 body."""
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []
    sent: list[dict[str, Any]] = []

    async def body(scope: dict[str, Any], receive: object, send: object) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    gate = TokenGate(body, BearerVerifier("sekret"))
    scope = {"type": "http", "method": "POST", "headers": [], "query_string": b""}
    anyio.run(gate, scope, _no_message, send)

    assert reached == []
    assert sent[0]["status"] == 401
    assert json.loads(sent[1]["body"]) == TokenGate.UNAUTHORIZED


def test_the_token_gate_accepts_the_bearer_header_and_the_query() -> None:
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []

    async def body(scope: dict[str, Any], receive: object, send: object) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: dict[str, Any]) -> None:
        del message

    gate = TokenGate(body, BearerVerifier("sekret"))
    scope = {"type": "http", "method": "POST", "headers": [], "query_string": b""}
    anyio.run(gate, {**scope, "headers": [(b"authorization", b"Bearer sekret")]}, _no_message, send)
    anyio.run(gate, {**scope, "query_string": b"token=sekret"}, _no_message, send)
    assert reached == ["served", "served"]


def test_the_sdk_verifier_answers_only_for_a_known_token() -> None:
    from mcp.server.auth.provider import AccessToken

    async def run() -> None:
        verifier = StaticTokenVerifier(
            {"good": AccessToken(token="good", client_id="cgu", scopes=["mcp"])}
        )
        accepted = await verifier.verify_token("good")
        assert accepted is not None
        assert accepted.client_id == "cgu"
        assert accepted.scopes == ["mcp"]
        assert await verifier.verify_token("bad") is None

    anyio.run(run)


def test_the_stdio_server_is_a_separate_tool_set() -> None:
    """`agent-mcp` must never gain the local tools (issue #18's hard boundary)."""
    from chatgpt_use.adapters.mcp import server as stdio

    names = {tool["name"] for tool in stdio.TOOLS}
    assert names == {"ask", "status", "resume", "cancel"}
    assert not names & {tool.name for tool in catalog_for_profile("full")}


# -- the gate covers every method that can read or change state --------------


@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
def test_the_token_gate_guards_every_stateful_method(method: str) -> None:
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []
    sent: list[dict[str, Any]] = []

    async def body(scope: dict[str, Any], receive: object, send: object) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    gate = TokenGate(body, BearerVerifier("sekret"))
    scope = {"type": "http", "method": method, "headers": [], "query_string": b""}
    anyio.run(gate, scope, _no_message, send)
    assert reached == [], method
    assert sent[0]["status"] == 401


def test_the_token_gate_lets_a_cors_preflight_through() -> None:
    """`OPTIONS` carries no data; blocking it breaks clients for nothing."""
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []

    async def body(scope: dict[str, Any], receive: object, send: object) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: dict[str, Any]) -> None:
        del message

    gate = TokenGate(body, BearerVerifier("sekret"))
    scope = {"type": "http", "method": "OPTIONS", "headers": [], "query_string": b""}
    anyio.run(gate, scope, _no_message, send)
    assert reached == ["served"]


def test_the_token_gate_reads_a_percent_encoded_query_token() -> None:
    """A connector URL-encodes the token; the gate has to undo that."""
    from chatgpt_use.adapters.mcp.remote import TokenGate

    reached: list[str] = []

    async def body(scope: dict[str, Any], receive: object, send: object) -> None:
        del scope, receive, send
        reached.append("served")

    async def send(message: dict[str, Any]) -> None:
        del message

    gate = TokenGate(body, BearerVerifier("a b+c"))
    scope = {
        "type": "http",
        "method": "POST",
        "headers": [],
        "query_string": b"token=a%20b%2Bc",
    }
    anyio.run(gate, scope, _no_message, send)
    assert reached == ["served"]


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
