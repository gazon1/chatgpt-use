"""Why the MCP servers are not built on the SDK's declarative tool API.

The review asked for both servers to move to FastMCP (renamed `MCPServer` in
`mcp` 2.x): schemas from signatures, no hand-registered handlers, no manual
result shaping. Two of those are now done or shared with the SDK. The rest is
NOT POSSIBLE without changing the frozen wire, and these tests are the proof,
so the decision cannot be quietly reversed by the next reader.
"""

from __future__ import annotations

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError


def test_the_declarative_server_answers_an_invalid_argument_with_a_tool_error() -> None:
    """The finding: invalid arguments must be a JSON-RPC -32602.

    `contract.json` → `mcp.stdio_server.methods.tools/call.error` fixes
    `{"code": -32602, "message": "invalid arguments for ask: unknown argument \"promptx\""}`.
    A declarative tool validates its signature and raises `ToolError`, which the
    protocol layer turns into a TOOL-level failure — a `result` with
    `isError: true` — not into the protocol error the contract names. A client
    that branches on `-32602` never sees it.
    """
    server = MCPServer(name="probe", version="0.0.1")

    @server.tool(name="ask", description="Send a prompt.")
    async def ask(prompt: str) -> str:
        return "ok"

    async def call() -> None:
        with pytest.raises(ToolError):
            await server.call_tool("ask", {})

    anyio.run(call)


def test_the_protocol_error_is_the_contracts_and_ours_to_write() -> None:
    """The server in the tree answers with the contract's -32602, not a result."""
    from mcp.shared.exceptions import MCPError

    from chatgpt_use.adapters.mcp.server import create_server

    server = create_server()
    handler = server.get_request_handler("tools/call")
    assert handler is not None

    class _Params:
        name = "ask"

        def __init__(self) -> None:
            self.arguments = {"promptx": "hi"}

    async def call() -> None:
        with pytest.raises(MCPError) as caught:
            await handler.handler(None, _Params())  # ty: ignore[invalid-argument-type]
        assert caught.value.code == -32602
        assert "unknown argument" in caught.value.message

    anyio.run(call)
