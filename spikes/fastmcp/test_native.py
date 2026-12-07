"""The measurements of the FastMCP-NATIVE implementation (issue #64).

The other file of this directory (`test_spike.py`) measures the first
prototype: the one that kept the frozen contract's shape. This one measures
the prototype that starts from FastMCP's public API, and it measures the
things the product actually promises, not the wire the old contract froze:

- the caller-facing server exposes exactly `ask`, `status`, `resume` and
  `cancel`, and no local tool;
- the remote server exposes exactly the catalog its profile allows;
- a cancellation reaches the owner of the operation;
- the HTTP body limit and the call cap hold;
- authentication holds, and a profile cannot see a tool it withheld.

Nothing here touches chatgpt.com, a tunnel or the network.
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

from native import build_http_app, build_stdio_server

from chatgpt_use.adapters.mcp.remote import MAX_BODY_BYTES, ToolCatalog
from chatgpt_use.adapters.mcp.server import ARGUMENTS
from chatgpt_use.adapters.tools.catalog import catalog_for_profile
from chatgpt_use.domain.packets import ToolResult

ROOT = Path(__file__).resolve().parents[2]
NATIVE = Path(__file__).resolve().parent / "native.py"

#: The headers the Streamable HTTP transport expects.
HTTP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


# -- the raw JSON-RPC client on stdio ---------------------------------------


class Stdio:
    """A raw JSON-RPC client on the server's stdin and stdout."""

    def __init__(self, **env: str) -> None:
        self._lines: queue.Queue[tuple[str, str]] = queue.Queue()
        self._process = subprocess.Popen(
            [sys.executable, str(NATIVE)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, **env},
        )
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read_out(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._lines.put(("out", line))

    def _read_err(self) -> None:
        assert self._process.stderr is not None
        for line in self._process.stderr:
            self._lines.put(("err", line))

    def send(self, message: dict[str, Any]) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps(message) + "\n")
        self._process.stdin.flush()

    def receive(self, timeout: float = 10.0) -> dict[str, Any] | None:
        """The next message from stdout, or None when the server says nothing."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                kind, line = self._lines.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                return None
            if kind == "out":
                return json.loads(line)
        return None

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

    def call(
        self, name: str, arguments: dict[str, Any], request_id: int = 2
    ) -> dict[str, Any] | None:
        self.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        return self.receive()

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


# -- the caller-facing server ------------------------------------------------


def test_the_stdio_server_exposes_exactly_the_caller_tools(stdio: Stdio) -> None:
    """`agent-mcp` is four tools, and not one local tool."""
    stdio.initialize()
    stdio.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    answer = stdio.receive()
    assert answer is not None
    names = {tool["name"] for tool in answer["result"]["tools"]}
    assert names == set(ARGUMENTS)
    assert names == {"ask", "status", "resume", "cancel"}
    assert "read_file" not in names
    assert "bash" not in names


def test_the_published_schema_is_the_models_schema(stdio: Stdio) -> None:
    """The arguments are described once: by the model the runner validates with."""
    stdio.initialize()
    stdio.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    answer = stdio.receive()
    assert answer is not None
    published = {tool["name"]: tool["inputSchema"] for tool in answer["result"]["tools"]}
    for name, model in ARGUMENTS.items():
        schema = published[name]
        # The model's own fields, with the model's own constraints and
        # descriptions: FastMCP builds the schema from the signature the
        # adapter builds from the model, so the two cannot drift apart.
        assert set(schema["properties"]) == set(model.model_fields)
        for field_name, field in model.model_fields.items():
            assert field.description == schema["properties"][field_name].get("description"), name
        assert schema.get("additionalProperties") is False
        assert set(schema.get("required", [])) == {
            field_name for field_name, field in model.model_fields.items() if field.is_required()
        }


def test_a_call_answers_the_envelope_twice(stdio: Stdio) -> None:
    """The envelope is the text AND the structured content."""
    stdio.initialize()
    answer = stdio.call("ask", {"prompt": "hi"})
    assert answer is not None
    result = answer["result"]
    assert result["isError"] is False
    envelope = result["structuredContent"]
    assert envelope["status"] == "completed"
    assert json.loads(result["content"][0]["text"]) == envelope


def test_invalid_arguments_answer_an_error_the_client_can_read(stdio: Stdio) -> None:
    """A wrong argument is refused, and the answer says what was wrong."""
    stdio.initialize()
    answer = stdio.call("ask", {"nope": 1})
    assert answer is not None
    result = answer["result"]
    assert result["isError"] is True
    assert "prompt" in result["content"][0]["text"]


def test_the_progress_notifications_carry_the_token() -> None:
    """Progress: the framework's own API, and only when the caller asked."""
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
        seen: list[dict[str, Any]] = []
        for _ in range(3):
            message = server.receive(timeout=5.0)
            assert message is not None
            if message.get("method") == "notifications/progress":
                seen.append(message["params"])
        assert seen
        assert seen[0]["progressToken"] == "spike-token"
        assert seen[0]["progress"] >= 1
    finally:
        server.close()


def test_a_cancellation_reaches_the_owner_of_the_operation() -> None:
    """The cancel reaches the runner, not only the waiting thread.

    The runner is the browser channel: it blocks until it is told to stop.
    A cancellation that never reached it would leave the operation running
    and the process waiting for it — so the process exiting promptly after the
    cancellation is the evidence that the flag arrived.
    """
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
                "params": {"requestId": 2, "reason": "the spike cancels it"},
            }
        )
        # No answer for a cancelled request.
        assert server.receive(timeout=2.0) is None
        # And the process ends: the thread it was waiting on was released.
        assert server._process.stdin is not None
        server._process.stdin.close()
        assert server._process.wait(timeout=10) == 0
    finally:
        server.close()


# -- the remote server -------------------------------------------------------


class FakeExecutor:
    """An executor that answers without touching the disk."""

    def __init__(self, content: str = "the file") -> None:
        self.content = content
        self.seen: list[dict[str, Any]] = []

    def execute(self, name, arguments, *, call_id="", cancelled=None) -> ToolResult:
        self.seen.append(dict(arguments))
        return ToolResult(id=call_id, ok=True, content=self.content)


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


def _catalog(executor: Any = None, profile: str = "read-only") -> ToolCatalog:
    return ToolCatalog(
        specs=tuple(catalog_for_profile(profile)),
        executor=executor or FakeExecutor(),
        read_only=profile == "read-only",
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://spike",
        headers=HTTP_HEADERS,
    )


@pytest.mark.anyio
async def test_the_http_server_serves_the_local_catalog() -> None:
    """The remote server has the local tools — and not the stdio ones."""
    app, inner = build_http_app(_catalog())
    async with inner.lifespan(inner), _client(app) as client:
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
async def test_a_profile_cannot_see_a_tool_it_withheld() -> None:
    """The read-only profile publishes the read-only tools and nothing else."""
    app, inner = build_http_app(_catalog(profile="read-only"))
    async with inner.lifespan(inner), _client(app) as client:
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
    assert "bash" not in names
    assert "write_file" not in names


@pytest.mark.anyio
async def test_the_token_is_required() -> None:
    """The framework's own authentication: no token, no answer."""
    app, inner = build_http_app(_catalog(), token="s3cret")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    async with inner.lifespan(inner), _client(app) as client:
        refused = await client.post("/mcp", json=body)
        with_header = await client.post(
            "/mcp", json=body, headers={**HTTP_HEADERS, "Authorization": "Bearer s3cret"}
        )
    assert refused.status_code == 401
    assert with_header.status_code == 200


@pytest.mark.anyio
async def test_the_query_token_still_works() -> None:
    """The `?token=` form: a connector that cannot send a header."""
    app, inner = build_http_app(_catalog(), token="s3cret")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    async with inner.lifespan(inner), _client(app) as client:
        with_query = await client.post("/mcp?token=s3cret", json=body)
        with_wrong = await client.post("/mcp?token=nope", json=body)
    assert with_query.status_code == 200
    assert with_wrong.status_code == 401


@pytest.mark.anyio
async def test_a_body_over_the_limit_is_refused() -> None:
    """The framework's own body limit: a body over the cap is refused."""
    app, inner = build_http_app(_catalog())
    big = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"path": "x" * (MAX_BODY_BYTES + 10)}},
    }
    async with inner.lifespan(inner), _client(app) as client:
        answer = await client.post("/mcp", json=big)
    assert answer.status_code == 413


@pytest.mark.anyio
async def test_the_local_tool_runs_with_the_arguments_the_caller_sent() -> None:
    """The executor gets the arguments — and only the ones that were sent."""
    executor = FakeExecutor()
    app, inner = build_http_app(_catalog(executor=executor))
    async with inner.lifespan(inner), _client(app) as client:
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
        answer = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
            },
        )
    assert answer.json()["result"]["content"][0]["text"] == "the file"
    assert executor.seen == [{"path": "a.txt"}]


@pytest.mark.anyio
async def test_the_calls_hold_at_the_cap() -> None:
    """The cap: no more tool calls run at once than the cap allows."""
    executor = SlowExecutor()
    app, inner = build_http_app(_catalog(executor=executor), max_concurrent=2)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "read_file", "arguments": {"path": "a.txt"}},
    }
    async with inner.lifespan(inner), _client(app) as client:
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


@pytest.mark.anyio
async def test_the_app_mounts_into_an_existing_asgi_app() -> None:
    """The FastMCP app goes into another ASGI app — with its lifespan."""
    from starlette.applications import Starlette
    from starlette.routing import Mount

    mcp_app, inner = build_http_app(_catalog())
    parent = Starlette(routes=[Mount("/mcp", app=mcp_app)], lifespan=inner.lifespan)
    async with parent.router.lifespan_context(parent), _client(parent) as client:
        answer = await client.post(
            "/mcp/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    assert answer.status_code == 200


@pytest.mark.anyio
async def test_the_stdio_server_is_built_without_a_tool_subclass() -> None:
    """No own class, no overridden schema: the tools are functions."""
    server = build_stdio_server(lambda name, arguments, cancelled: {"status": "completed"})
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == set(ARGUMENTS)
    for tool in tools:
        assert type(tool).__name__ == "FunctionTool"
