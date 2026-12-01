"""The MCP server, driven by the official MCP SDK client (issue #12).

The protocol-level tests of issue #12 are not assertions about a fixture:
they start the server and talk to it. The client is the official SDK, so the
server has to speak the protocol a real MCP client speaks — the handshake,
the tool catalog, the tool result and the error codes.

The client talks over stdio (the transport the contract fixes), in a
subprocess: that is the transport the adapter ships with. The raw JSON-RPC
cases — a parse error, a notification, a cancellation — are written by hand,
because the SDK client has no way to send them.

Nothing here touches chatgpt.com: the tool runner answers with the envelope
of a port that has no browser channel yet.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError
from mcp.types import TextContent

from chatgpt_use.adapters.mcp.server import (
    PROGRESS_INTERVAL_SECS,
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    TOOLS,
    McpStdioServer,
    answer,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
STDIO_CONTRACT = CONTRACT["mcp"]["stdio_server"]

#: The command that starts the server: the module, in this interpreter.
SERVER_COMMAND = [sys.executable, "-m", "chatgpt_use.adapters.mcp.server"]


def _server_environment() -> dict[str, str]:
    """The environment of the server subprocess."""
    import os

    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    return env


async def _with_session(body: Any) -> Any:
    """Run `body` with a connected SDK client."""
    params = StdioServerParameters(
        command=SERVER_COMMAND[0],
        args=SERVER_COMMAND[1:],
        env=_server_environment(),
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        return await body(session)


def _run(body: Any) -> Any:
    """Run an async test body: no async plugin, just anyio."""
    return anyio.run(_with_session, body)


# -- the SDK client ---------------------------------------------------------


def test_the_sdk_client_completes_the_handshake() -> None:
    """The official client accepts the server: the handshake is a real one."""

    async def body(session: ClientSession) -> None:
        result = await session.initialize()
        assert result.protocol_version == PROTOCOL_VERSION
        assert result.server_info.name == "chatgpt-use"
        assert result.instructions
        assert result.capabilities.tools is not None

    _run(body)


def test_the_sdk_client_reads_the_tool_catalog() -> None:
    """The catalog the SDK reads is the catalog of the contract."""

    async def body(session: ClientSession) -> None:
        tools = await session.list_tools()
        assert [tool.name for tool in tools.tools] == ["ask", "status", "resume", "cancel"]
        ask = next(tool for tool in tools.tools if tool.name == "ask")
        assert ask.input_schema["required"] == ["prompt"]

    _run(body)


def test_the_sdk_client_calls_a_tool_and_gets_the_envelope() -> None:
    """A tool result carries the envelope as text AND as structuredContent."""

    async def body(session: ClientSession) -> None:
        await session.initialize()
        result = await session.call_tool("ask", {"prompt": "hello"})
        assert result.is_error is True  # the channel is not ported yet
        assert result.structured_content["status"] == "unavailable"
        content = result.content[0]
        assert isinstance(content, TextContent)
        assert content.text == json.dumps(
            result.structured_content, ensure_ascii=False, separators=(",", ":")
        )

    _run(body)


def test_the_sdk_client_sees_the_invalid_arguments_error() -> None:
    """Bad arguments are a JSON-RPC error with the code of the contract."""

    async def body(session: ClientSession) -> None:
        await session.initialize()
        with pytest.raises(MCPError) as caught:
            await session.call_tool("ask", {"promptx": "hello"})
        assert caught.value.error.code == -32602
        assert "unknown argument" in caught.value.error.message

    _run(body)


def test_the_sdk_client_pings_the_server() -> None:
    """`ping` is answered with an empty result."""

    async def body(session: ClientSession) -> None:
        await session.initialize()
        assert await session.send_ping() is not None

    _run(body)


# -- the contract -----------------------------------------------------------


def test_the_tool_catalog_is_the_catalog_of_the_contract() -> None:
    """The adapter serves the tools the contract fixes, with their schemas."""
    assert tuple(STDIO_CONTRACT["methods"]["tools/list"]) == TOOLS


def test_the_protocol_versions_are_the_ones_the_contract_fixes() -> None:
    """The handshake speaks a version the contract names."""
    assert PROTOCOL_VERSION in STDIO_CONTRACT["protocol_versions"]
    assert tuple(STDIO_CONTRACT["protocol_versions"]) == SUPPORTED_PROTOCOL_VERSIONS


def test_the_handshake_is_the_handshake_of_the_contract() -> None:
    """`initialize` answers exactly what the contract fixes."""
    server = McpStdioServer()
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert response is not None
    assert response["result"] == STDIO_CONTRACT["methods"]["initialize"]


def test_a_ping_is_the_ping_of_the_contract() -> None:
    """`ping` answers exactly what the contract fixes."""
    server = McpStdioServer()
    response = server.handle({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert response == STDIO_CONTRACT["methods"]["ping"]


def test_a_tool_result_is_the_result_of_the_contract() -> None:
    """`tools/call` answers exactly what the contract fixes."""
    server = McpStdioServer(lambda name, arguments, cancelled: {"status": "completed"})
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"prompt": "hello"}},
        }
    )
    assert response == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": STDIO_CONTRACT["methods"]["tools/call"]["result"],
    }


def test_a_bad_argument_is_the_error_of_the_contract() -> None:
    """The invalid-params error is the one the contract spells out."""
    server = McpStdioServer()
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"promptx": "hello"}},
        }
    )
    assert response == STDIO_CONTRACT["methods"]["tools/call"]["error"]


# -- the raw transport ------------------------------------------------------


def _speak(lines: list[str]) -> list[dict[str, Any]]:
    """Send raw lines to the server and collect the answers it writes."""
    process = subprocess.Popen(
        SERVER_COMMAND,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_server_environment(),
    )
    assert process.stdin is not None
    assert process.stdout is not None
    out, _ = process.communicate("\n".join(lines) + "\n", timeout=30)
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def test_a_line_that_is_not_json_is_a_parse_error() -> None:
    """`contract.json` → `mcp.stdio_server.error_codes`: -32700."""
    answers = _speak(["this is not json"])
    assert answers == [
        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
    ]


def test_a_notification_is_never_answered() -> None:
    """A request without an id gets no response."""
    answers = _speak([json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})])
    assert answers == []


def test_an_unknown_notification_is_not_answered() -> None:
    """A notification is never answered, not even with an error."""
    answers = _speak([json.dumps({"jsonrpc": "2.0", "method": "no/such/method"})])
    assert answers == []


def test_an_unknown_method_is_a_method_not_found() -> None:
    """-32601: the method is not one the server serves."""
    answers = _speak([json.dumps({"jsonrpc": "2.0", "id": 1, "method": "no/such/method"})])
    assert answers[0]["error"]["code"] == -32601


def test_a_wrong_jsonrpc_version_is_an_invalid_request() -> None:
    """-32600: the envelope has to be JSON-RPC 2.0."""
    answers = _speak([json.dumps({"jsonrpc": "1.0", "id": 1, "method": "ping"})])
    assert answers[0]["error"]["code"] == -32600


def test_a_cancelled_call_gets_no_response() -> None:
    """`notifications/cancelled` stops the matching call: no answer comes."""
    server = McpStdioServer()
    # The transport says the call starts before it hands it to its worker.
    server.begin(7)
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 7},
        }
    )
    assert server.cancelled(7) is True
    assert (
        answer(
            server,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"prompt": "hello"}},
            },
        )
        is None
    )


def test_a_cancelled_id_can_be_used_again() -> None:
    """A finished call frees its id: the next request with it is answered."""
    server = McpStdioServer()
    server.begin(7)
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 7},
        }
    )
    answer(
        server,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"prompt": "hello"}},
        },
    )
    assert server.cancelled(7) is False
    response = answer(
        server,
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"prompt": "hello"}},
        },
    )
    assert response is not None
    assert response["id"] == 7


def test_a_cancellation_of_an_unknown_id_is_forgotten() -> None:
    """Cancelling an id that does not run is a no-op, as MCP says."""
    server = McpStdioServer()
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 404},
        }
    )
    assert server.cancelled(404) is False
    response = answer(
        server,
        {
            "jsonrpc": "2.0",
            "id": 404,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"prompt": "hello"}},
        },
    )
    assert response is not None


def test_a_cancellation_while_the_call_runs_kills_the_answer() -> None:
    """The call that is cancelled while it runs gets NO response either."""
    started = threading.Event()
    finished: list[Any] = []

    def runner(name: str, arguments: Any, cancelled: Any) -> dict[str, Any]:
        started.set()
        while not cancelled():
            time.sleep(0.005)
        return {"status": "cancelled"}

    server = McpStdioServer(runner)
    message = {
        "jsonrpc": "2.0",
        "id": 9,
        "method": "tools/call",
        "params": {"name": "ask", "arguments": {"prompt": "hello"}},
    }

    def run() -> None:
        finished.append(answer(server, message))

    worker = threading.Thread(target=run)
    worker.start()
    assert started.wait(10)
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 9},
        }
    )
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert finished == [None]


def test_a_call_without_a_cancellation_is_answered() -> None:
    """The normal path: the call is answered."""
    server = McpStdioServer()
    response = answer(
        server,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"prompt": "hello"}},
        },
    )
    assert response is not None
    assert response["id"] == 3


# -- the progress -----------------------------------------------------------


def test_a_call_with_a_progress_token_reports_the_progress() -> None:
    """`notifications/progress` carries the token the caller sent."""
    notifications: list[dict[str, Any]] = []

    def notify(message: Mapping[str, Any]) -> None:
        notifications.append(dict(message))

    def runner(name: str, arguments: Any, cancelled: Any) -> dict[str, Any]:
        time.sleep(0.2)
        return {"status": "completed"}

    server = McpStdioServer(runner, notify=notify, progress_interval=0.05)
    server.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "ask",
                "arguments": {"prompt": "hello"},
                "_meta": {"progressToken": "token-1"},
            },
        }
    )
    time.sleep(0.2)
    assert notifications, "the server reported no progress"
    first = notifications[0]
    assert first["method"] == "notifications/progress"
    assert first["params"]["progressToken"] == "token-1"
    assert first["params"]["progress"] >= 1
    assert first["params"]["message"].startswith("waiting for ChatGPT (")


def test_a_call_without_a_progress_token_reports_no_progress() -> None:
    """No token, no progress: the caller did not ask for it."""
    notifications: list[dict[str, Any]] = []

    def notify(message: Mapping[str, Any]) -> None:
        notifications.append(dict(message))

    server = McpStdioServer(
        lambda name, arguments, cancelled: {"status": "completed"},
        notify=notify,
        progress_interval=0.05,
    )
    server.handle(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {"prompt": "hello"}},
        }
    )
    time.sleep(0.2)
    assert notifications == []


def test_a_progress_token_that_is_not_a_string_or_a_number_is_invalid() -> None:
    """-32602: the token has to be a string or a number."""
    server = McpStdioServer()
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "ask",
                "arguments": {"prompt": "hello"},
                "_meta": {"progressToken": {"nope": True}},
            },
        }
    )
    assert response is not None
    assert response["error"]["code"] == -32602
    assert "progress token" in response["error"]["message"]


def test_the_progress_interval_is_the_one_the_contract_fixes() -> None:
    assert STDIO_CONTRACT["progress"]["interval_secs"] == PROGRESS_INTERVAL_SECS
