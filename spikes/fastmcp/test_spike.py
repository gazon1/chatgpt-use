"""The measurements behind the decision in docs/adr/0002-fastmcp-spike.md.

These tests drive the FastMCP prototype of spikes/fastmcp/prototype.py over
the real transports: a subprocess on stdio with raw JSON-RPC lines, and an ASGI
client on HTTP. Nothing here touches chatgpt.com, a tunnel or the network.

A test that fails is a finding, not a bug to fix: where FastMCP cannot answer
the frozen contract, the test says so with xfail(strict=True), so the day
FastMCP can, the spike notices.
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from prototype import build_http_app

from chatgpt_use.adapters.mcp.remote import MAX_BODY_BYTES, ToolCatalog
from chatgpt_use.adapters.mcp.server import _contract_schema
from chatgpt_use.adapters.tools.catalog import catalog_for_profile
from chatgpt_use.domain.packets import ToolResult, ToolSpec

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
STDIO = CONTRACT["mcp"]["stdio_server"]
PROTOTYPE = Path(__file__).resolve().parent / "prototype.py"

#: The headers the Streamable HTTP transport expects.
HTTP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


class Stdio:
    """A raw JSON-RPC client on the server's stdin and stdout."""

    def __init__(self, **env: str) -> None:
        self._lines: queue.Queue[str] = queue.Queue()
        self._process = subprocess.Popen(
            [sys.executable, str(PROTOTYPE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={**os.environ, **env},
        )
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._lines.put(line)

    def send(self, message: dict[str, Any]) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps(message) + "\n")
        self._process.stdin.flush()

    def send_raw(self, line: str) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(line + "\n")
        self._process.stdin.flush()

    def receive(self, timeout: float = 10.0) -> dict[str, Any] | None:
        """The next message, or None when the server says nothing in time."""
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            return None
        return json.loads(line)

    def initialize(self, version: str = "2025-06-18") -> dict[str, Any]:
        self.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": version,
                    "capabilities": {},
                    "clientInfo": {"name": "spike", "version": "1"},
                },
            }
        )
        answer = self.receive()
        assert answer is not None
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return answer

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        self._process.terminate()
        self._process.wait(timeout=10)


@pytest.fixture
def stdio():
    server = Stdio()
    yield server
    server.close()


def test_initialize_negotiates_the_contract_versions() -> None:
    """The server answers with the version the client asked for."""
    for version in STDIO["protocol_versions"]:
        server = Stdio()
        try:
            answer = server.initialize(version)
            assert answer["result"]["protocolVersion"] == version
        finally:
            server.close()


@pytest.mark.xfail(
    reason="FastMCP always registers its prompt, resource and logging handlers, "
    "so the SDK derives more capabilities than the contract freezes"
)
def test_initialize_capabilities_are_the_contract_ones(stdio: Stdio) -> None:
    """The contract freezes the capabilities: only tools, and no listChanged."""
    answer = stdio.initialize()
    assert answer["result"]["capabilities"] == STDIO["methods"]["initialize"]["capabilities"]


@pytest.mark.xfail(
    reason="the SDK negotiates its own versions: it answers a version the contract "
    "does not know with its newest one (2025-11-25), not the contract's 2025-06-18"
)
def test_an_unknown_version_falls_back_to_the_contract_one() -> None:
    """A version the server does not know is answered with the contract's."""
    server = Stdio()
    try:
        answer = server.initialize("1999-01-01")
        assert (
            answer["result"]["protocolVersion"] == STDIO["methods"]["initialize"]["protocolVersion"]
        )
    finally:
        server.close()


def test_tools_list_is_the_contract_catalog(stdio: Stdio) -> None:
    """The catalog is the contract's, field for field."""
    stdio.initialize()
    stdio.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    answer = stdio.receive()
    assert answer is not None
    published = {tool["name"]: tool for tool in answer["result"]["tools"]}
    contract = {tool["name"]: tool for tool in STDIO["methods"]["tools/list"]}
    assert set(published) == set(contract)
    for name, entry in contract.items():
        got = published[name]
        assert set(got) == set(entry), f"{name}: {sorted(got)} != {sorted(entry)}"
        # The published schema is the Pydantic one; the contract's is the same
        # schema in the contract's spelling.
        assert _contract_schema(got["inputSchema"]) == entry["inputSchema"]
        assert json.dumps(_contract_schema(got["inputSchema"]), sort_keys=True) == json.dumps(
            entry["inputSchema"], sort_keys=True
        )
        assert got["description"] == entry["description"]


def test_invalid_arguments_answer_the_contract_error(stdio: Stdio) -> None:
    """A bad call is a JSON-RPC error, with the contract's code and message."""
    stdio.initialize()
    stdio.send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"promptx": "x"}},
        }
    )
    answer = stdio.receive()
    assert answer == STDIO["methods"]["tools/call"]["error"]


def test_unknown_tool_answers_the_contract_error(stdio: Stdio) -> None:
    """A tool the server does not have is an invalid-params error."""
    stdio.initialize()
    stdio.send(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "nope", "arguments": {}},
        }
    )
    answer = stdio.receive()
    assert answer is not None
    assert answer["error"]["code"] == -32602
    assert answer["error"]["message"] == "tools/call: unknown tool 'nope'"


def test_a_successful_call_carries_the_envelope_twice(stdio: Stdio) -> None:
    """The envelope is the text AND the structured content."""
    stdio.initialize()
    stdio.send(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"prompt": "hi"}},
        }
    )
    answer = stdio.receive()
    assert answer is not None
    result = answer["result"]
    assert result["isError"] is False
    assert result["structuredContent"] == {
        "status": "completed",
        "result": {"text": "ask answered"},
    }
    assert result["content"][0]["text"] == json.dumps(
        result["structuredContent"], separators=(",", ":")
    )


@pytest.mark.xfail(
    reason="FastMCP's stdio transport is the SDK's, and the SDK drops a line that "
    "is not JSON instead of answering the contract's -32700"
)
def test_an_unparseable_line_answers_a_parse_error(stdio: Stdio) -> None:
    """The contract's -32700: a line that is not JSON is answered."""
    stdio.initialize()
    stdio.send_raw("this is not json")
    answer = stdio.receive(timeout=2.0)
    assert answer is not None
    assert answer["error"]["code"] == -32700


def test_an_unknown_method_answers_method_not_found(stdio: Stdio) -> None:
    """A method the server does not have is -32601."""
    stdio.initialize()
    stdio.send({"jsonrpc": "2.0", "id": 2, "method": "no/such"})
    answer = stdio.receive()
    assert answer is not None
    assert answer["error"]["code"] == -32601


def test_a_cancelled_call_gets_no_answer() -> None:
    """The contract: a cancelled call is stopped and gets NO response."""
    server = Stdio(CHATGPT_USE_SPIKE_TOOL="slow")
    try:
        server.initialize()
        server.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"prompt": "hi"}},
            }
        )
        time.sleep(0.5)
        server.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 2, "reason": "the spike measures this"},
            }
        )
        assert server.receive(timeout=3.0) is None
    finally:
        server.close()


def test_the_progress_notifications_carry_the_token() -> None:
    """The contract's progress notification: the token, the count, the message."""
    server = Stdio(CHATGPT_USE_SPIKE_TOOL="slow", CHATGPT_USE_SPIKE_PROGRESS_SECS="0.2")
    try:
        server.initialize()
        server.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "ask",
                    "arguments": {"prompt": "hi"},
                    "_meta": {"progressToken": "spike-token"},
                },
            }
        )
        answer = server.receive(timeout=5.0)
        assert answer is not None
        assert answer["method"] == "notifications/progress"
        params = answer["params"]
        assert params["progressToken"] == "spike-token"
        assert params["progress"] >= 1
        assert params["message"].startswith("waiting for ChatGPT (")
    finally:
        server.close()


# -- the remote server, over HTTP -------------------------------------------


class FakeExecutor:
    """An executor that answers without touching the disk."""

    def __init__(self, content: str = "the file") -> None:
        self.content = content

    def execute(self, name, arguments, *, call_id="", cancelled=None) -> ToolResult:
        return ToolResult(id=call_id, ok=True, content=self.content)


def _catalog(specs: list[ToolSpec] | None = None) -> Any:
    return ToolCatalog(
        specs=tuple(specs if specs is not None else catalog_for_profile("read-only")),
        executor=FakeExecutor(),
        read_only=True,
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )


class SlowExecutor:
    """An executor that holds the call open, so the cap can be seen."""

    def __init__(self) -> None:
        self.live = 0
        self.peak = 0
        self.release = threading.Event()
        self._lock = threading.Lock()

    def execute(self, name, arguments, *, call_id="", cancelled=None) -> ToolResult:
        with self._lock:
            self.live += 1
            self.peak = max(self.peak, self.live)
        try:
            self.release.wait(10)
            return ToolResult(id=call_id, ok=True, content="done")
        finally:
            with self._lock:
                self.live -= 1


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://spike",
        headers=HTTP_HEADERS,
    )


@pytest.mark.anyio
async def test_the_http_app_serves_the_local_catalog() -> None:
    """The remote server has the local tools — and not the stdio ones."""
    stack = build_http_app(_catalog())
    async with stack.lifespan(), _client(stack.app) as client:
        await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "spike", "version": "1"},
                },
            },
        )
        answer = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {tool["name"] for tool in answer.json()["result"]["tools"]}
    assert "read_file" in names
    assert "ask" not in names


@pytest.mark.anyio
async def test_the_http_app_wants_the_token() -> None:
    """The token gate: the header, the query form, and the refusal body."""
    stack = build_http_app(_catalog(), token="s3cret")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    async with stack.lifespan(), _client(stack.app) as client:
        refused = await client.post("/mcp", json=body)
        with_header = await client.post(
            "/mcp", json=body, headers={"Authorization": "Bearer s3cret"}
        )
        with_query = await client.post("/mcp?token=s3cret", json=body)
    assert refused.status_code == 401
    assert refused.json() == CONTRACT["mcp"]["http_server"]["auth"]["unauthorized_body"]
    assert with_header.status_code == 200
    assert with_query.status_code == 200


@pytest.mark.anyio
async def test_the_http_app_refuses_a_body_over_the_limit() -> None:
    """The body limit: a body over the cap is refused, not read."""
    stack = build_http_app(_catalog())
    big = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"path": "x" * (MAX_BODY_BYTES + 10)}},
    }
    async with stack.lifespan(), _client(stack.app) as client:
        answer = await client.post("/mcp", json=big)
    assert answer.status_code == 400
    assert answer.json()["error"]["code"] == -32600


@pytest.mark.anyio
async def test_the_http_app_runs_the_local_tool() -> None:
    """A tool call answers with the tool's content."""
    stack = build_http_app(_catalog())
    async with stack.lifespan(), _client(stack.app) as client:
        answer = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
            },
        )
    result = answer.json()["result"]
    assert result["content"][0]["text"] == "the file"
    assert result["isError"] is False


@pytest.mark.anyio
async def test_the_http_app_holds_the_calls_at_the_cap() -> None:
    """The cap: no more tool calls run at once than the cap allows."""
    executor = SlowExecutor()
    catalog = ToolCatalog(
        specs=tuple(catalog_for_profile("read-only")),
        executor=executor,
        read_only=True,
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )
    stack = build_http_app(catalog, max_concurrent=2)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
    }
    async with stack.lifespan(), _client(stack.app) as client:
        calls = [asyncio.create_task(client.post("/mcp", json=call)) for _ in range(4)]
        for _ in range(100):
            if executor.live >= 2:
                break
            await asyncio.sleep(0.05)
        assert executor.live == 2
        executor.release.set()
        answers = await asyncio.gather(*calls)
    assert all(answer.status_code == 200 for answer in answers)
    assert executor.peak == 2
