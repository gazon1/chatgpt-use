"""The MCP HTTP server's wire, decided from outside the process (issue #18).

`docs/contract/contract.json` → `mcp.http_server` is the arbiter: the
endpoints, the status codes, the JSON-RPC error codes, the handshake and the
result shape.

`test_mcp_remote.py` speaks the SDK's client to the same server and decides
the TOOL surface — the catalog, the schemas, the results. This module decides
the other half: the plain HTTP wire a connector sees, with no MCP client in
the way. Every request here is one raw POST of a JSON-RPC message to a real
loopback socket, and every answer is read as the bytes that came back.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import anyio
import httpx

from chatgpt_use.adapters.mcp import remote
from test_mcp_remote import _catalog, _Host

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
SERVER = CONTRACT["mcp"]["http_server"]

#: What an MCP client sends: the body is JSON, and the answer may be either
#: JSON or an event stream.
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def _initialize(version: str) -> dict[str, Any]:
    """The parameters of an `initialize` request, for one protocol version."""
    return {
        "protocolVersion": version,
        "capabilities": {},
        "clientInfo": {"name": "contract-probe", "version": "1"},
    }


def _rpc(
    method: str, *, id: int | None = 1, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """One JSON-RPC message. Without an id it is a notification."""
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if id is not None:
        message["id"] = id
    if params is not None:
        message["params"] = params
    return message


def _wire(
    tmp_path: Path,
    body: Any,
    *,
    profile: str = "read-only",
    token: str | None = None,
) -> None:
    """Serve the server on a loopback port and hand a plain client to `body`."""
    app = remote.build_app(
        _catalog(tmp_path, profile),
        host="127.0.0.1",
        port=0,
        token=token,
    )

    async def run() -> None:
        async with _Host(app) as url, httpx.AsyncClient(base_url=url, timeout=10.0) as client:
            await body(client)

    anyio.run(run)


def test_the_handshake_answers_with_the_version_the_client_asked_for(tmp_path: Path) -> None:
    """`mcp.http_server.methods.initialize`: the client's version comes back."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH,
            json=_rpc("initialize", params=_initialize("2024-11-05")),
            headers=HEADERS,
        )
        assert response.status_code == SERVER["status_codes"]["ok"]
        assert response.json()["result"]["protocolVersion"] == "2024-11-05"

    _wire(tmp_path, body)


def test_the_handshake_falls_back_to_the_servers_own_version(tmp_path: Path) -> None:
    """A version the server does not speak is answered with one it does."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH,
            json=_rpc("initialize", params=_initialize("1999-01-01")),
            headers=HEADERS,
        )
        assert response.status_code == SERVER["status_codes"]["ok"]
        negotiated = response.json()["result"]["protocolVersion"]
        assert negotiated != "1999-01-01"
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", negotiated)

    _wire(tmp_path, body)


def test_the_handshake_reports_the_server_of_the_contract(tmp_path: Path) -> None:
    """`mcp.http_server.methods.initialize.result`: the server and its tools."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH,
            json=_rpc("initialize", params=_initialize("2024-11-05")),
            headers=HEADERS,
        )
        result = response.json()["result"]
        assert result["serverInfo"] == SERVER["methods"]["initialize"]["result"]["serverInfo"]
        assert result["capabilities"] == SERVER["methods"]["initialize"]["result"]["capabilities"]

    _wire(tmp_path, body)


def test_the_tool_list_is_the_catalog_of_the_contract(tmp_path: Path) -> None:
    """`mcp.http_server.methods.tools/list`: the published catalog."""
    shape = SERVER["methods"]["tools/list"]["shape"]

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(remote.MCP_PATH, json=_rpc("tools/list"), headers=HEADERS)
        assert response.status_code == SERVER["status_codes"]["ok"]
        listed = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        assert set(listed) == {
            entry["name"] for entry in CONTRACT["tools"]["catalog"] if entry["read_only"]
        }
        published = listed[shape["name"]]
        assert published["description"] == shape["description"]
        assert published["inputSchema"] == shape["inputSchema"]
        catalogued = next(
            entry for entry in CONTRACT["tools"]["catalog"] if entry["name"] == shape["name"]
        )
        assert published["inputSchema"] == catalogued["input_schema"]

    _wire(tmp_path, body)


def test_a_tool_call_answers_with_the_result_of_the_contract(tmp_path: Path) -> None:
    """`mcp.http_server.methods.tools/call.success`: the text and the flag."""
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH,
            json=_rpc(
                "tools/call",
                params={"name": "read_file", "arguments": {"path": "a.txt"}},
            ),
            headers=HEADERS,
        )
        assert response.status_code == SERVER["status_codes"]["ok"]
        result = response.json()["result"]
        assert result["isError"] is False
        text = result["content"][0]["text"]
        assert "alpha" in text
        assert result["structuredContent"] == {"content": text, "isError": False}

    _wire(tmp_path, body)


def test_the_read_only_profile_refuses_a_mutating_tool(tmp_path: Path) -> None:
    """`mcp.http_server.methods.tools/call.read_only_refusal`: the sentence."""
    expected = SERVER["methods"]["tools/call"]["read_only_refusal"]["result"]

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH,
            json=_rpc(
                "tools/call",
                params={"name": "write_file", "arguments": {"path": "x.txt", "content": "x"}},
            ),
            headers=HEADERS,
        )
        result = response.json()["result"]
        assert result["isError"] is True
        assert result["content"][0]["text"] == expected["content"][0]["text"]

    _wire(tmp_path, body)


def test_a_notification_is_answered_with_no_body(tmp_path: Path) -> None:
    """`mcp.http_server.status_codes.notification`: accepted, and nothing more."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH, json=_rpc("notifications/initialized", id=None), headers=HEADERS
        )
        assert response.status_code == SERVER["status_codes"]["notification"]
        assert response.content == b""

    _wire(tmp_path, body)


def test_a_body_that_is_not_json_is_a_parse_error(tmp_path: Path) -> None:
    """`mcp.http_server.error_codes`: a body that is not JSON is -32700."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(remote.MCP_PATH, content=b"{not json", headers=HEADERS)
        assert response.status_code == SERVER["status_codes"]["bad_request"]
        error = response.json()["error"]
        assert error["code"] == -32700
        assert str(error["code"]) in SERVER["error_codes"]

    _wire(tmp_path, body)


def test_an_unknown_method_is_a_method_not_found(tmp_path: Path) -> None:
    """`mcp.http_server.error_codes`: a method nobody serves is -32601."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(remote.MCP_PATH, json=_rpc("nope"), headers=HEADERS)
        assert response.status_code == SERVER["status_codes"]["ok"]
        error = response.json()["error"]
        assert error["code"] == -32601
        assert str(error["code"]) in SERVER["error_codes"]

    _wire(tmp_path, body)


def test_a_request_without_a_method_is_an_invalid_params_error(tmp_path: Path) -> None:
    """`mcp.http_server.error_codes`: a request with no method is -32602."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH, json={"jsonrpc": "2.0", "id": 1}, headers=HEADERS
        )
        assert response.status_code == SERVER["status_codes"]["bad_request"]
        error = response.json()["error"]
        assert error["code"] == -32602
        assert str(error["code"]) in SERVER["error_codes"]

    _wire(tmp_path, body)


def test_an_unknown_path_is_a_not_found(tmp_path: Path) -> None:
    """`mcp.http_server.status_codes.not_found`: a path nobody serves."""

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.get("/nope")
        assert response.status_code == SERVER["status_codes"]["not_found"]

    _wire(tmp_path, body)


def test_the_root_alias_is_gone(tmp_path: Path) -> None:
    """`mcp.http_server.endpoints`: the MCP route is ONE url, `/mcp`.

    The old SDK app published `/` as well. A client is told one url now, and
    the other one is a plain `Not Found` — the catch-all of the contract.
    """

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post("/", json=_rpc("tools/list"), headers=HEADERS)
        assert response.status_code == SERVER["status_codes"]["not_found"]

    _wire(tmp_path, body)


def test_bad_arguments_are_a_tool_error_and_not_a_protocol_error(tmp_path: Path) -> None:
    """`mcp.http_server.methods.tools/call.invalid_arguments`: the call is
    answered, with `isError` and the framework's validation text.

    The answer carries no `structuredContent`: the refusal is the
    framework's, and the framework does not know the product's envelope.
    """

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(
            remote.MCP_PATH,
            json=_rpc(
                "tools/call",
                params={"name": "read_file", "arguments": {"path": "a.txt", "limit": None}},
            ),
            headers=HEADERS,
        )
        assert response.status_code == SERVER["status_codes"]["ok"]
        result = response.json()["result"]
        assert result["isError"] is True
        assert result["content"][0]["type"] == "text"
        assert "limit" in result["content"][0]["text"]
        assert "structuredContent" not in result

    _wire(tmp_path, body)


def test_a_request_without_a_token_is_refused(tmp_path: Path) -> None:
    """`mcp.http_server.auth`: 401, and the framework's body.

    The gate is the framework's: a request that presents no token is
    answered with an empty body and a `WWW-Authenticate` header.
    """

    async def body(client: httpx.AsyncClient) -> None:
        response = await client.post(remote.MCP_PATH, json=_rpc("tools/list"), headers=HEADERS)
        assert response.status_code == SERVER["status_codes"]["unauthorized"]
        assert response.content == b""
        assert response.headers["www-authenticate"] == "Bearer"

    _wire(tmp_path, body, token="s3cret")


def test_a_body_over_the_limit_is_refused(tmp_path: Path) -> None:
    """`mcp.http_server.limits`: a body over the cap is -32600."""

    async def body(client: httpx.AsyncClient) -> None:
        oversized = "x" * (SERVER["limits"]["max_body_bytes"] + 1)
        response = await client.post(
            remote.MCP_PATH,
            json=_rpc(
                "tools/call",
                params={"name": "read_file", "arguments": {"path": oversized}},
            ),
            headers=HEADERS,
        )
        assert response.status_code == SERVER["status_codes"]["body_too_large"]
        error = response.json()["error"]
        assert error["code"] == -32600
        assert str(error["code"]) in SERVER["error_codes"]

    _wire(tmp_path, body)
