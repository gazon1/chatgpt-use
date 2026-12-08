"""The protocol shapes the contract fixes (issue #12).

The MCP servers and the Anthropic-compatible endpoint arrive with #18 and #19.
Their *implementation* is not here yet, and `tests/python/test_protocol_gate.py`
makes sure it cannot land without protocol-level tests.

What this module decides is the other half: the wire shapes themselves. The
contract is normative — `contract.json` → `mcp` and → `serve` are the exact
bytes a client sees — so the shapes are pinned here as golden values: the
JSON-RPC envelopes and error codes, the MCP tool results, the Anthropic
message and the SSE event order.

These are assertions about the contract, not about an implementation. A
protocol test that exercises the servers will be added by #18 and #19; until
then, this is what the offline suite can honestly prove.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.contract

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
MCP = CONTRACT["mcp"]
SERVE = CONTRACT["serve"]["endpoint"]

#: The JSON-RPC error codes the specification reserves for the server.
JSON_RPC_RESERVED = {
    -32700: "parse error",
    -32600: "invalid request",
    -32601: "method not found",
    -32602: "invalid params",
    -32603: "internal error",
    -32000: "server error",
}


def _events(body: str) -> list[tuple[str, dict[str, object]]]:
    """The `event:`/`data:` pairs of an SSE body."""
    pairs = []
    for block in body.strip().split("\n\n"):
        name = ""
        data = ""
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = line.removeprefix("data: ")
        assert name and data, f"a block of the stream has no event or no data: {block!r}"
        pairs.append((name, json.loads(data)))
    return pairs


# ---------------------------------------------------------------------------
# The MCP servers
# ---------------------------------------------------------------------------


def test_the_json_rpc_error_codes_are_the_reserved_ones() -> None:
    """The servers use the codes the JSON-RPC specification reserves."""
    for server in ("http_server", "stdio_server"):
        codes = {int(code) for code in MCP[server]["error_codes"]}
        assert codes <= set(JSON_RPC_RESERVED), server


def test_the_two_servers_agree_on_the_codes_they_share() -> None:
    """A client that talks to both servers reads the same codes the same way."""
    http = {int(code) for code in MCP["http_server"]["error_codes"]}
    stdio = {int(code) for code in MCP["stdio_server"]["error_codes"]}
    assert http & stdio == {-32600, -32601, -32602}


def test_the_http_server_answers_an_unauthorized_request_with_a_json_rpc_error() -> None:
    """The OAuth mode's 401 body is a JSON-RPC error, not an HTTP error page.

    The token mode's 401 is the framework's, so the contract describes it in
    prose rather than pinning bytes that are not ours.
    """
    body = MCP["http_server"]["auth"]["unauthorized_body"]["oauth"]
    assert body["jsonrpc"] == "2.0"
    assert body["id"] is None
    assert body["error"]["code"] == -32000
    assert body["error"]["message"]
    assert MCP["http_server"]["auth"]["unauthorized_body"]["token"]
    assert MCP["http_server"]["status_codes"]["unauthorized"] == 401


def test_the_json_rpc_envelopes_hold_exactly_the_three_keys() -> None:
    """A JSON-RPC response is `jsonrpc`, `id` and exactly one of the two."""
    envelopes = [
        MCP["http_server"]["methods"]["initialize"],
        *MCP["http_server"]["methods"]["tools/call"].values(),
    ]
    for envelope in envelopes:
        assert set(envelope) in (
            {"jsonrpc", "id", "result"},
            {"jsonrpc", "id", "error"},
        ), envelope
        assert envelope["jsonrpc"] == "2.0"
        assert "result" not in envelope or "error" not in envelope


def test_the_initialize_result_carries_the_protocol_version_and_the_server() -> None:
    """The handshake is what the client negotiates on."""
    result = MCP["http_server"]["methods"]["initialize"]["result"]
    # The HTTP server NEGOTIATES the version, so the contract names a
    # placeholder: the client's version comes back when the server speaks it,
    # and the server's own latest otherwise. The stdio server pins one, and
    # the contract fixes it.
    assert result["protocolVersion"].startswith("<")
    assert result["capabilities"]["tools"] == {"listChanged": True}
    assert result["serverInfo"]["name"] == CONTRACT["package"]["name"]
    stdio = MCP["stdio_server"]["methods"]["initialize"]
    # The stdio server negotiates the version as well: the framework's
    # handshake is the only handshake.
    assert stdio["protocolVersion"].startswith("<")
    assert stdio["capabilities"]["tools"]["listChanged"] is True
    assert stdio["serverInfo"]["name"] == CONTRACT["package"]["name"]


def test_a_tool_result_is_text_and_a_flag() -> None:
    """A tool result is a list of content blocks and one error flag."""
    call = MCP["http_server"]["methods"]["tools/call"]
    for name in ("success", "tool_error", "read_only_refusal", "invalid_arguments"):
        result = call[name]["result"]
        assert result["isError"] is (name != "success"), name
        assert result["content"], name
        for block in result["content"]:
            assert block["type"] == "text"
            assert isinstance(block["text"], str)


def test_a_refused_call_carries_no_structured_content() -> None:
    """The framework's refusals are the framework's answer, and it is text.

    A result the executor produced carries the answer twice — as text and as
    `structuredContent`. A result the framework refused (bad arguments, an
    unknown tool) carries it once: the framework does not know the product's
    envelope, so it cannot fill the second view in.
    """
    call = MCP["http_server"]["methods"]["tools/call"]
    assert "structuredContent" in call["success"]["result"]
    assert "structuredContent" not in call["invalid_arguments"]["result"]


def test_a_tool_call_without_a_name_is_an_invalid_params_error() -> None:
    """The missing parameter is reported with the reserved code."""
    error = MCP["http_server"]["methods"]["tools/call"]["missing_name"]["error"]
    assert error["code"] == -32602
    assert error["message"]


def test_the_stdio_tool_result_carries_the_structured_content() -> None:
    """The stdio server returns the envelope both as text and as structured content."""
    result = MCP["stdio_server"]["methods"]["tools/call"]["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["status"] == "completed"
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]


def test_the_endpoints_are_the_ones_the_contract_lists() -> None:
    """The HTTP server listens on the paths the contract names."""
    endpoints = MCP["http_server"]["endpoints"]
    json_rpc = {entry["path"] for entry in endpoints if entry["note"] == "JSON-RPC"}
    assert json_rpc == {"/mcp"}
    for entry in endpoints:
        if entry["path"] in json_rpc:
            assert entry["method"] == "POST"
            assert entry["status"] == 200
    catch_all = [entry for entry in endpoints if entry["path"] == "*"]
    assert len(catch_all) == 1
    assert catch_all[0]["status"] == 404


def test_a_notification_is_answered_with_no_body() -> None:
    """A request without an id is a notification: HTTP 202, no body."""
    assert MCP["http_server"]["status_codes"]["notification"] == 202
    assert MCP["http_server"]["methods"]["notifications/initialized"].startswith("no response")


# ---------------------------------------------------------------------------
# The Anthropic-compatible endpoint
# ---------------------------------------------------------------------------


def test_the_endpoint_answers_the_two_documented_routes() -> None:
    """`/v1/models` lists the models, `/v1/messages` takes a message."""
    routes = {(entry["method"], entry["path"]): entry for entry in SERVE["routes"]}
    assert routes[("GET", "/v1/models")]["status"] == 200
    assert routes[("POST", "/v1/messages")]["status"] == 200
    assert routes[("*", "*")]["status"] == 404


def test_a_message_response_is_the_shape_a_client_expects() -> None:
    """The text response is an Anthropic message."""
    message = SERVE["response"]["text"]
    assert message["type"] == "message"
    assert message["role"] == "assistant"
    assert message["stop_reason"] == "end_turn"
    assert message["content"][0]["type"] == "text"
    assert set(message["usage"]) == {"input_tokens", "output_tokens"}


def test_a_tool_use_response_names_the_tool() -> None:
    """A tool call is a content block of the type `tool_use`."""
    message = SERVE["response"]["tool_use"]
    block = message["content"][0]
    assert block["type"] == "tool_use"
    assert block["name"]
    assert block["input"] == {"path": "src/main.rs"}
    assert message["stop_reason"] == "tool_use"


def test_a_channel_failure_is_reported_as_a_message() -> None:
    """A failure of the channel is a 200 with an explanatory text block, so
    the caller sees it in the conversation instead of crashing."""
    error = SERVE["response"]["error"]
    assert error["type"] == "message"
    assert error["content"][0]["type"] == "text"
    assert "error" in error["content"][0]["text"].lower()


def test_a_malformed_request_is_the_anthropic_error_shape() -> None:
    """A body the endpoint cannot parse is a typed error."""
    bad_request = SERVE["response"]["bad_request"]
    assert bad_request["type"] == "error"
    assert bad_request["error"]["type"] == "invalid_request_error"


def test_the_stream_keeps_the_order_the_contract_fixes() -> None:
    """The SSE events arrive in the order the contract names."""
    sse = SERVE["sse"]
    assert sse["content_type"] == "text/event-stream"
    pairs = _events(sse["body"])
    assert [name for name, _ in pairs] == sse["events"]
    for name, data in pairs:
        assert data["type"] == name


def test_the_stream_ends_with_the_stop_events() -> None:
    """A reply is finished, not cut off: the last events are the stop ones."""
    names = [name for name, _ in _events(SERVE["sse"]["body"])]
    assert names[0] == "message_start"
    assert names[-2:] == ["message_delta", "message_stop"]
    assert "content_block_start" in names
    assert "content_block_delta" in names
    assert "content_block_stop" in names


def test_the_request_needs_a_model() -> None:
    """The request shape is what the endpoint parses."""
    request = SERVE["request"]
    assert "model" in request and "required" in request["model"]
    assert "stream" in request
    assert "messages" in request
