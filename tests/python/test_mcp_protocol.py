"""The MCP server on stdio, driven by the SDK client and by the raw transport.

The server runs on FastMCP (ADR 0002), so the protocol, the framing, the
handshake and the validation of the arguments are the framework's. What these
tests decide is what the product promises: the catalog is exactly
`ask/status/resume/cancel`, a bad argument is refused, a cancellation reaches
the runner, the progress is reported only when it was asked for, and the
envelope is the answer.

Two clients do the talking, because both are needed:

* the official SDK client (`mcp`), over stdio — the handshake, the tool
  catalog, the tool result and the errors have to be the ones a real MCP
  client expects;
* raw JSON lines, written by hand — the cases the SDK client cannot send:
  a line that is not JSON, an unknown method, a progress token and a
  cancellation.

Nothing here touches chatgpt.com: the tool runner answers with the envelope
of a port that has no browser channel yet.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from chatgpt_use.adapters.mcp.server import (
    PROGRESS_INTERVAL_SECS,
    build_stdio_server,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
STDIO_CONTRACT = CONTRACT["mcp"]["stdio_server"]

#: The command that starts the server: the module, in this interpreter.
SERVER_COMMAND = [sys.executable, "-m", "chatgpt_use.adapters.mcp.server"]

#: The protocol version the tests ask for: the one the SDK speaks.
PROTOCOL_VERSION = "2025-06-18"

#: A runner that answers every call with the envelope of a completed turn.
COMPLETED_RUNNER = """
def RUNNER(name, arguments, cancelled):
    return {"status": "completed"}
"""

#: A runner that answers after a while: long enough for a progress report.
LATE_RUNNER = """
import time


def RUNNER(name, arguments, cancelled):
    time.sleep(0.3)
    return {"status": "completed"}
"""

#: A runner that writes the arguments it received to stderr.
ECHO_RUNNER = """
import json
import sys


def RUNNER(name, arguments, cancelled):
    sys.stderr.write("ARGS " + json.dumps(arguments, sort_keys=True) + "\\n")
    sys.stderr.flush()
    return {"status": "completed"}
"""

#: A runner that runs until the call is cancelled.
SLOW_RUNNER = """
import sys
import time


def RUNNER(name, arguments, cancelled):
    sys.stderr.write("RUNNER-START\\n")
    sys.stderr.flush()
    while not cancelled():
        time.sleep(0.01)
    sys.stderr.write("RUNNER-CANCELLED\\n")
    sys.stderr.flush()
    return {"status": "cancelled"}
"""


#: A runner whose first call runs until it is cancelled; the next one answers.
CANCELLABLE_RUNNER = """
import sys
import time

_state = {"first": True}


def RUNNER(name, arguments, cancelled):
    if _state["first"]:
        _state["first"] = False
        sys.stderr.write("RUNNER-START\\n")
        sys.stderr.flush()
        while not cancelled():
            time.sleep(0.01)
        sys.stderr.write("RUNNER-CANCELLED\\n")
        sys.stderr.flush()
        return {"status": "cancelled"}
    return {"status": "completed"}
"""


def _server_environment() -> dict[str, str]:
    """The environment of the server subprocess."""
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _command(runner: str | None = None, progress_interval: float | None = None) -> list[str]:
    """The command that serves stdio with a runner of the test's choosing.

    The server is the adapter's own `build_stdio_server`: the tests drive the
    transport that ships, not a stand-in for it.
    """
    if runner is None and progress_interval is None:
        return SERVER_COMMAND
    code = "import anyio\nimport chatgpt_use.adapters.mcp.server as srv\n"
    if runner is not None:
        code += runner
    code += "anyio.run(lambda: srv.build_stdio_server(RUNNER"
    if progress_interval is not None:
        code += f", progress_interval={progress_interval}"
    code += ").run_stdio_async(show_banner=False))\n"
    return [sys.executable, "-c", code]


class _Transport:
    """The server subprocess, spoken to over the raw JSON-lines transport.

    The transport keeps stdin open until the test closes it: a call that is
    in flight when the input ends is cancelled by the server, so a test that
    wants the answer reads it before it closes the input.
    """

    def __init__(self, command: list[str] | None = None) -> None:
        self.process = subprocess.Popen(
            command or SERVER_COMMAND,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=_server_environment(),
        )
        self.answers: list[dict[str, Any]] = []
        self.errors: list[str] = []
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            line = line.strip()
            if line:
                self.answers.append(json.loads(line))

    def _read_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.errors.append(line.rstrip("\n"))

    def send(self, message: dict[str, Any]) -> None:
        """Send one message."""
        self.send_line(json.dumps(message))

    def send_line(self, line: str) -> None:
        """Send one line, whatever it says."""
        assert self.process.stdin is not None
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()

    def handshake(self) -> None:
        """Do what a client does before it asks for anything."""
        self.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "chatgpt-use-tests", "version": "1"},
                },
            }
        )
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def wait_for(self, count: int, timeout: float = 20.0) -> list[dict[str, Any]]:
        """Wait until the server has answered `count` times."""
        deadline = time.monotonic() + timeout
        while len(self.answers) < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.answers

    def wait_for_stderr(self, needle: str, timeout: float = 20.0) -> bool:
        """Wait until the server writes a line that carries `needle`."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(needle in line for line in self.errors):
                return True
            time.sleep(0.01)
        return False

    def close(self) -> None:
        """Close the input, wait for the server to end and close the pipes.

        The pipes are closed HERE: left to the collector they warn about
        themselves on the way out, and the strict warning policy turns that
        into a failure of whichever test happened to trigger the collection.
        """
        if self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.kill()
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()


# -- the SDK client ---------------------------------------------------------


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


def test_the_sdk_client_completes_the_handshake() -> None:
    """The official client accepts the server: the handshake is a real one."""

    async def body(session: ClientSession) -> None:
        result = await session.initialize()
        assert result.protocol_version in STDIO_CONTRACT["protocol_versions"]
        assert result.server_info.name == "chatgpt-use"
        assert result.instructions
        assert result.capabilities.tools is not None

    _run(body)


def test_the_sdk_client_reads_the_tool_catalog() -> None:
    """The catalog the SDK reads is the catalog of the contract."""

    async def body(session: ClientSession) -> None:
        await session.initialize()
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


def test_the_sdk_client_sees_the_invalid_arguments_as_a_tool_error() -> None:
    """Bad arguments are a TOOL error: the result carries `isError`.

    The framework validates the arguments and reports them as the answer of
    the call, not as a protocol error. A client that branches on `isError`
    sees them; a client that waits for a JSON-RPC error does not.
    """

    async def body(session: ClientSession) -> None:
        await session.initialize()
        result = await session.call_tool("ask", {"promptx": "hello"})
        assert result.is_error is True
        block = result.content[0]
        assert isinstance(block, TextContent)
        assert "promptx" in block.text

    _run(body)


def test_the_sdk_client_pings_the_server() -> None:
    """`ping` is answered with an empty result."""

    async def body(session: ClientSession) -> None:
        await session.initialize()
        assert await session.send_ping() is not None

    _run(body)


# -- the contract -----------------------------------------------------------


def test_the_tool_catalog_is_the_catalog_of_the_contract() -> None:
    """The adapter serves the tools the contract fixes, with their schemas.

    The schemas are GENERATED from the argument models — the same models the
    request is validated with — rather than hand-written beside them. This
    test is what keeps the generated answer honest: the contract is the
    expectation, and a model that states something the contract does not fails
    here instead of shipping a second, drifting description.
    """

    async def catalog() -> list[dict[str, Any]]:
        tools = await build_stdio_server().list_tools()
        return [
            {
                "description": tool.description,
                "inputSchema": tool.parameters,
                "name": tool.name,
            }
            for tool in tools
        ]

    served = {entry["name"]: entry for entry in anyio.run(catalog)}
    wanted = {entry["name"]: entry for entry in STDIO_CONTRACT["methods"]["tools/list"]}
    assert set(served) == set(wanted)
    for name, want in wanted.items():
        assert served[name] == {
            "description": want["description"],
            "inputSchema": want["inputSchema"],
            "name": want["name"],
        }, name


def test_the_protocol_versions_are_the_ones_the_contract_fixes() -> None:
    """The handshake speaks the versions the framework speaks."""
    from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

    assert tuple(STDIO_CONTRACT["protocol_versions"]) == HANDSHAKE_PROTOCOL_VERSIONS


def test_the_handshake_is_the_handshake_of_the_contract() -> None:
    """`initialize` answers what the contract fixes."""
    transport = _Transport()
    try:
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "chatgpt-use-tests", "version": "1"},
                },
            }
        )
        answers = transport.wait_for(1)
    finally:
        transport.close()
    wanted = STDIO_CONTRACT["methods"]["initialize"]
    result = answers[0]["result"]
    assert result["capabilities"] == wanted["capabilities"]
    assert result["instructions"] == wanted["instructions"]
    assert result["serverInfo"] == wanted["serverInfo"]
    assert result["protocolVersion"] == PROTOCOL_VERSION


def test_the_handshake_falls_back_to_the_version_the_contract_fixes() -> None:
    """A client that asks for a version the server does not know gets one it does."""
    transport = _Transport()
    try:
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "1999-01-01",
                    "capabilities": {},
                    "clientInfo": {"name": "chatgpt-use-tests", "version": "1"},
                },
            }
        )
        answers = transport.wait_for(1)
    finally:
        transport.close()
    assert answers[0]["result"]["protocolVersion"] in STDIO_CONTRACT["protocol_versions"]


@pytest.mark.parametrize("version", STDIO_CONTRACT["protocol_versions"])
def test_the_handshake_answers_with_the_version_the_client_asked_for(version: str) -> None:
    """A client that asks for one of the versions gets that one."""
    transport = _Transport()
    try:
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": version,
                    "capabilities": {},
                    "clientInfo": {"name": "chatgpt-use-tests", "version": "1"},
                },
            }
        )
        answers = transport.wait_for(1)
    finally:
        transport.close()
    assert answers[0]["result"]["protocolVersion"] == version


def test_a_ping_is_the_ping_of_the_contract() -> None:
    """`ping` answers exactly what the contract fixes."""
    transport = _Transport()
    try:
        transport.handshake()
        transport.send({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        answers = transport.wait_for(2)
    finally:
        transport.close()
    assert answers[1] == STDIO_CONTRACT["methods"]["ping"]


def test_a_tool_result_is_the_result_of_the_contract() -> None:
    """`tools/call` answers exactly what the contract fixes."""
    transport = _Transport(_command(COMPLETED_RUNNER))
    try:
        transport.handshake()
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"prompt": "hello"}},
            }
        )
        answers = transport.wait_for(2)
    finally:
        transport.close()
    assert answers[1] == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": STDIO_CONTRACT["methods"]["tools/call"]["result"],
    }


def test_a_bad_argument_is_the_error_of_the_contract() -> None:
    """A bad argument is the TOOL error the contract spells out."""
    transport = _Transport()
    try:
        transport.handshake()
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"promptx": "hello"}},
            }
        )
        answers = transport.wait_for(2)
    finally:
        transport.close()
    answer = answers[1]
    assert answer["id"] == 1
    assert answer["result"]["isError"] is True
    assert answer["result"]["content"][0]["type"] == "text"


# -- the advertised schema is the enforced schema ----------------------------


def _call(transport: _Transport, arguments: dict[str, Any], name: str = "ask") -> dict[str, Any]:
    """Ask for one tool call and return the answer of the server."""
    transport.send(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    answers = transport.wait_for(2)
    return answers[1]


def _refusal(transport: _Transport, arguments: dict[str, Any], name: str = "ask") -> str:
    """The text of the refusal of a call the server refuses."""
    answer = _call(transport, arguments, name)
    assert answer["result"]["isError"] is True
    return str(answer["result"]["content"][0]["text"])


def test_an_empty_prompt_is_rejected() -> None:
    """The `minLength` the catalog advertises is enforced."""
    transport = _Transport()
    try:
        transport.handshake()
        message = _refusal(transport, {"prompt": ""})
    finally:
        transport.close()
    assert "at least 1 character" in message


def test_too_many_images_are_rejected() -> None:
    """The `maxItems` the catalog advertises is enforced."""
    transport = _Transport()
    try:
        transport.handshake()
        message = _refusal(transport, {"prompt": "hi", "images": [f"{n}.png" for n in range(11)]})
    finally:
        transport.close()
    assert "at most 10 items" in message


def test_a_timeout_below_the_minimum_is_rejected() -> None:
    """The `minimum` the catalog advertises is enforced."""
    transport = _Transport()
    try:
        transport.handshake()
        message = _refusal(transport, {"prompt": "hi", "timeout_secs": 0})
    finally:
        transport.close()
    assert "greater than or equal to 1" in message


def test_a_timeout_above_the_maximum_is_rejected() -> None:
    """The `maximum` the catalog advertises is enforced."""
    transport = _Transport()
    try:
        transport.handshake()
        message = _refusal(transport, {"prompt": "hi", "timeout_secs": 3601})
    finally:
        transport.close()
    assert "less than or equal to 3600" in message


def test_a_missing_required_argument_is_rejected() -> None:
    """A tool without its required argument is refused."""
    transport = _Transport()
    try:
        transport.handshake()
        message = _refusal(transport, {}, name="status")
    finally:
        transport.close()
    assert "request_id" in message
    assert "Missing required" in message


def test_an_unknown_tool_is_rejected() -> None:
    """A tool the catalog does not have is refused."""
    transport = _Transport()
    try:
        transport.handshake()
        message = _refusal(transport, {}, name="nope")
    finally:
        transport.close()
    assert "Unknown tool" in message


# -- the validated arguments are the ones the runner gets --------------------


def test_a_string_timeout_is_rejected() -> None:
    """The types of the catalog are the types the server accepts.

    The schema says `timeout_secs` is an integer. A coercing validator would
    let the string "30" through and hand the runner a string it never asked
    for, so the models are strict.
    """
    transport = _Transport()
    try:
        transport.handshake()
        message = _refusal(transport, {"prompt": "hi", "timeout_secs": "30"})
    finally:
        transport.close()
    assert "valid integer" in message


def test_the_runner_receives_the_validated_arguments() -> None:
    """The runner gets the arguments the validator accepted.

    The runner is the implementation the adapter injects: it has to receive
    the validated arguments, not the dictionary the caller happened to send.
    """
    transport = _Transport(_command(ECHO_RUNNER))
    try:
        transport.handshake()
        _call(transport, {"prompt": "hello"})
        assert transport.wait_for_stderr('"prompt": "hello"')
    finally:
        transport.close()


def test_the_runner_receives_every_argument_of_the_tool() -> None:
    """What the caller did not send arrives as the model's default.

    The framework fills the model's defaults before the tool is called, so
    the runner sees the whole argument set: an argument the caller left out
    is null, and an argument the caller sent as null is null too.
    """
    transport = _Transport(_command(ECHO_RUNNER))
    try:
        transport.handshake()
        _call(transport, {"prompt": "hello", "context": None})
        assert transport.wait_for_stderr('"context": null')
        assert transport.wait_for_stderr('"timeout_secs": null')
    finally:
        transport.close()


# -- the raw transport ------------------------------------------------------


def test_a_line_that_is_not_json_is_dropped() -> None:
    """The transport is the framework's: a line that is not JSON is dropped."""
    transport = _Transport()
    try:
        transport.send_line("this is not json")
        time.sleep(0.5)
        answers = list(transport.answers)
    finally:
        transport.close()
    assert answers == []


def test_a_notification_is_never_answered() -> None:
    """A request without an id gets no response."""
    transport = _Transport()
    try:
        transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        time.sleep(0.5)
        answers = list(transport.answers)
    finally:
        transport.close()
    assert answers == []


def test_an_unknown_notification_is_not_answered() -> None:
    """A notification is never answered, not even with an error."""
    transport = _Transport()
    try:
        transport.send({"jsonrpc": "2.0", "method": "no/such/method"})
        time.sleep(0.5)
        answers = list(transport.answers)
    finally:
        transport.close()
    assert answers == []


def test_an_unknown_method_is_a_method_not_found() -> None:
    """-32601: the method is not one the server serves."""
    transport = _Transport()
    try:
        transport.send({"jsonrpc": "2.0", "id": 1, "method": "no/such/method"})
        answers = transport.wait_for(1)
    finally:
        transport.close()
    assert answers[0]["error"]["code"] == -32601


def test_a_wrong_jsonrpc_version_is_not_answered() -> None:
    """The envelope has to be JSON-RPC 2.0, and a wrong one is dropped."""
    transport = _Transport()
    try:
        transport.send({"jsonrpc": "1.0", "id": 1, "method": "ping"})
        time.sleep(0.5)
        answers = list(transport.answers)
    finally:
        transport.close()
    assert answers == []


# -- the cancellation -------------------------------------------------------


def test_a_cancelled_call_gets_no_response() -> None:
    """`notifications/cancelled` stops the matching call: no answer comes.

    The test goes through the transport the adapter ships: the server runs
    `build_stdio_server` in a subprocess, the call is made over the real
    JSON-lines transport, and the cancellation is a real
    `notifications/cancelled`.
    """
    transport = _Transport(_command(SLOW_RUNNER))
    try:
        transport.handshake()
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"prompt": "hello"}},
            }
        )
        assert transport.wait_for_stderr("RUNNER-START"), "the call did not start"
        transport.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 7},
            }
        )
        assert transport.wait_for_stderr("RUNNER-CANCELLED"), "the call was not stopped"
        time.sleep(0.5)
        answers = list(transport.answers)
    finally:
        transport.close()
    assert [answer for answer in answers if answer.get("id") == 7] == []


def test_a_cancelled_call_does_not_stop_the_next_one() -> None:
    """A cancelled call frees the transport: the next call is answered.

    The first call is really in flight when it is cancelled — the runner says
    it started — and it gets no answer. The next call is answered on its own.
    A cancellation that arrives before the call started would prove nothing,
    so the test waits for the runner.
    """
    transport = _Transport(_command(CANCELLABLE_RUNNER))
    try:
        transport.handshake()
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"prompt": "hello"}},
            }
        )
        assert transport.wait_for_stderr("RUNNER-START"), "the call did not start"
        transport.send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 7},
            }
        )
        assert transport.wait_for_stderr("RUNNER-CANCELLED"), "the call was not stopped"
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"prompt": "hello"}},
            }
        )
        deadline = time.monotonic() + 20.0
        while not any(answer.get("id") == 8 for answer in transport.answers):
            if time.monotonic() > deadline:
                break
            time.sleep(0.01)
        time.sleep(0.5)
        answers = list(transport.answers)
    finally:
        transport.close()
    assert [answer for answer in answers if answer.get("id") == 7] == []
    assert next(answer for answer in answers if answer.get("id") == 8)["result"][
        "structuredContent"
    ] == {"status": "completed"}


# -- the progress -----------------------------------------------------------


def test_a_call_with_a_progress_token_reports_the_progress() -> None:
    """`notifications/progress` carries the token the caller sent."""
    transport = _Transport(_command(LATE_RUNNER, progress_interval=0.05))
    try:
        transport.handshake()
        transport.send(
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
        transport.wait_for(2)
        time.sleep(0.3)
        answers = list(transport.answers)
    finally:
        transport.close()
    progress = [answer for answer in answers if answer.get("method") == "notifications/progress"]
    assert progress, "the server reported no progress"
    assert progress[0]["params"]["progressToken"] == "token-1"
    assert progress[0]["params"]["progress"] >= 1
    assert progress[0]["params"]["message"].startswith("waiting for ChatGPT (")


def test_a_call_without_a_progress_token_reports_no_progress() -> None:
    """No token, no progress: the caller did not ask for it."""
    transport = _Transport(_command(LATE_RUNNER, progress_interval=0.05))
    try:
        transport.handshake()
        transport.send(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "ask", "arguments": {"prompt": "hello"}},
            }
        )
        transport.wait_for(2)
        time.sleep(0.3)
        answers = list(transport.answers)
    finally:
        transport.close()
    assert [answer for answer in answers if answer.get("method") == "notifications/progress"] == []


def test_a_progress_token_that_is_not_a_string_or_a_number_is_refused() -> None:
    """The token has to be a string or a number: the request is refused."""
    transport = _Transport()
    try:
        transport.handshake()
        transport.send(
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
        answers = transport.wait_for(2)
    finally:
        transport.close()
    assert answers[1]["error"]["code"] == -32602


def test_the_progress_interval_is_the_one_the_contract_fixes() -> None:
    assert STDIO_CONTRACT["progress"]["interval_secs"] == PROGRESS_INTERVAL_SECS
