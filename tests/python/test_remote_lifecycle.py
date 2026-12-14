"""The remote MCP server: the paths it serves, the limits it keeps, how it stops.

The three things this file decides are the ones a client cannot see from the
tool surface:

- the contract publishes ONE URL (`POST /mcp`) and it reaches the server;
- the body slot is taken BEFORE the body is read and given back when the
  request is answered, so a request that waits for a slot holds no body
  memory — eight long calls and a ninth must queue, not be refused;
- a signal stops the server, its calls and their children.

The signal test runs the server in a SEPARATE PROCESS, because the defect it
guards against is about process ownership: a server that handles its own
shutdown in-process cannot show that nothing is left behind.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import psutil
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from starlette.types import Message, Receive, Scope, Send

from chatgpt_use.adapters.mcp import remote
from chatgpt_use.adapters.mcp.remote import ToolCatalog
from chatgpt_use.adapters.tools.catalog import catalog_for_profile
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode
from chatgpt_use.domain.packets import ToolResult

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
HTTP_SERVER = CONTRACT["mcp"]["http_server"]

#: A number no other process on the machine has in its command line, so the
#: test can look for the child the tool call started and for its absence
#: afterwards.
MARKER = "918273645"


def _catalog(tmp_path: Path, profile: str = "read-only") -> ToolCatalog:
    return ToolCatalog(
        specs=tuple(catalog_for_profile(profile)),
        executor=ToolExecutor(cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True),
        read_only=profile == "read-only",
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )


class _BlockingExecutor:
    """A tool executor whose calls block until they are released.

    The concurrency limits are about how many calls RUN at once, so the test
    needs calls that stay running: a stub that returns immediately would let
    the ninth call find a free slot for the wrong reason.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = 0
        self.max_running = 0
        self.released = threading.Event()

    def close(self) -> bool:
        """The fake owns nothing, so closing it always succeeds."""
        return True

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str = "",
        cancelled: threading.Event | None = None,
    ) -> ToolResult:
        del name, arguments, cancelled
        with self._lock:
            self._running += 1
            self.max_running = max(self.max_running, self._running)
        try:
            self.released.wait(30)
            return ToolResult(id=call_id, ok=True, content="ok")
        finally:
            with self._lock:
                self._running -= 1

    def running(self) -> int:
        with self._lock:
            return self._running


def _call(name: str) -> dict[str, Any]:
    """A `tools/call` request for `name`."""
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": {"path": "a.txt"}},
    }


async def _serve(catalog: ToolCatalog, active: remote.ActiveCalls | None = None):
    """The app on a loopback port; yields the base URL."""
    app = remote.build_app(catalog, host="127.0.0.1", port=0, active=active)
    server = remote.build_server(app, host="127.0.0.1", port=0)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{port}", server, task


# -- the paths the contract publishes ---------------------------------------


def test_the_published_path_serves_the_server_over_a_real_client(tmp_path: Path) -> None:
    """`POST /mcp` is published in the contract, so it has to be served.

    The official SDK client is pointed at the published path: a client that
    was told `/mcp` has to reach the tools.
    """
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")

    async def body() -> None:
        base, server, task = await _serve(_catalog(tmp_path))
        try:
            url = f"{base}/mcp"
            async with (
                streamable_http_client(url) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                listed = await session.list_tools()
                assert [tool.name for tool in listed.tools] == [
                    spec.name for spec in catalog_for_profile("read-only")
                ]
                result = await session.call_tool("read_file", {"path": "a.txt"})
                assert result.is_error is False
                content = result.content[0]
                assert isinstance(content, TextContent)
                assert content.text.strip() == "alpha"
        finally:
            server.should_exit = True
            await task

    asyncio.run(body())


def test_only_the_published_url_is_served(tmp_path: Path) -> None:
    """`contract.json` -> `mcp.http_server.endpoints` names `/mcp` and only it."""
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")

    async def body() -> None:
        base, server, task = await _serve(_catalog(tmp_path))
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                served = await client.post(base + "/mcp", json=_call("read_file"))
                assert served.status_code == 200
                assert served.json()["result"]["isError"] is False
                elsewhere = await client.post(base + "/", json=_call("read_file"))
            assert elsewhere.status_code == 404
        finally:
            server.should_exit = True
            await task

    asyncio.run(body())


def test_a_call_without_a_name_is_the_contract_error(tmp_path: Path) -> None:
    """The contract's `-32602` for a request without a `name`, over HTTP.

    `contract.json` -> `mcp.http_server.methods.tools/call.missing_name` is
    the whole body, so the answer is compared to it byte for byte.
    """
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")

    async def body() -> None:
        base, server, task = await _serve(_catalog(tmp_path))
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                absent = await client.post(
                    base + "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {},
                    },
                )
                assert absent.status_code == 200
                assert absent.json() == HTTP_SERVER["methods"]["tools/call"]["missing_name"]
                # A name that is there but is not a tool is a TOOL error: the
                # framework knows the catalog and says so in the answer.
                empty = await client.post(
                    base + "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": ""},
                    },
                )
                assert empty.status_code == 200
                assert empty.json()["result"]["isError"] is True
        finally:
            server.should_exit = True
            await task

    asyncio.run(body())


# -- the body slot and the call slot ----------------------------------------


def test_the_body_slot_is_held_until_the_request_is_answered() -> None:
    """A slot exists exactly while its body is alive.

    The slot used to be released as soon as the body was READ, while the body
    stayed in memory until the request was answered — so the number of bodies
    in the server was the number of WAITING requests, not the number of
    slots (review round 4). The slot is taken before the read and given back
    after the answer, and a request that waits for one holds no body at all.
    """
    served: list[str] = []
    release = threading.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        del scope, send
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        served.append("served")
        # The app is still busy: this is where a long tool call would be.
        while not release.is_set():
            await asyncio.sleep(0.01)

    async def receive() -> Message:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: Message) -> None:
        del message

    async def both() -> None:
        limit = remote.BodyLimit(app, max_concurrent=1)
        first = asyncio.create_task(limit({"type": "http", "method": "POST"}, receive, send))
        await asyncio.sleep(0.05)
        # The first request is inside the app: its body is alive, so its slot
        # is still taken. The second one waits for it.
        assert limit._slots.borrowed_tokens == 1
        second = asyncio.create_task(limit({"type": "http", "method": "POST"}, receive, send))
        await asyncio.sleep(0.05)
        assert served == ["served"]
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(both())
    assert served == ["served", "served"]


def test_a_ninth_call_queues_instead_of_being_refused(tmp_path: Path) -> None:
    """Eight long calls and a ninth: the ninth WAITS, it is not refused.

    The call cap queues, and so does the body cap: a request that waits for
    a slot must not be told `429` for a slot it will eventually get. While it
    waits it holds no body, because the body is not read until it has a slot.
    """
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    executor = _BlockingExecutor()
    catalog = ToolCatalog(
        specs=tuple(catalog_for_profile("read-only")),
        executor=executor,
        read_only=True,
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )

    async def body() -> None:
        base, server, task = await _serve(catalog)
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                calls = [
                    asyncio.create_task(client.post(base + "/mcp", json=_call("read_file")))
                    for _ in range(9)
                ]
                for _ in range(300):
                    if executor.running() >= remote.MAX_CONCURRENT_TOOL_CALLS:
                        break
                    await asyncio.sleep(0.02)
                assert executor.running() == remote.MAX_CONCURRENT_TOOL_CALLS
                # Nothing has answered yet: the ninth call is queued.
                assert not any(call.done() for call in calls)
                executor.released.set()
                responses = await asyncio.gather(*calls)
            statuses = {response.status_code for response in responses}
            assert statuses == {200}, statuses
        finally:
            executor.released.set()
            server.should_exit = True
            await task

    asyncio.run(body())
    # The ninth call waited for a slot: eight ran at once, never nine.
    assert executor.max_running == remote.MAX_CONCURRENT_TOOL_CALLS


def test_a_call_that_arrives_after_the_shutdown_is_refused(tmp_path: Path) -> None:
    """A shutdown a request can overtake is not a shutdown (review round 2).

    The registry refuses a call that registers once the shutdown began, so the
    tool does not run at all: the file is not written, and the client is told
    the server is going away. Setting the cancel flag was not enough — the
    file write polls nothing, so it would have changed the project.
    """
    registry = remote.ActiveCalls()

    async def body() -> None:
        base, server, task = await _serve(_catalog(tmp_path, profile="full"), active=registry)
        try:
            registry.cancel_all()
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    base + "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "write_file",
                            "arguments": {"path": "new.txt", "content": "changed"},
                        },
                    },
                )
            assert response.status_code == 200
            result = response.json()["result"]
            assert result["isError"] is True
            assert result["content"][0]["text"] == remote.SHUTDOWN_REFUSAL
        finally:
            server.should_exit = True
            await task

    asyncio.run(body())
    assert not (tmp_path / "new.txt").exists(), "the tool ran after the shutdown"


# -- the signal ---------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _processes_with(marker: str) -> list[int]:
    """The pids of the processes whose command line carries `marker`."""
    found = []
    for process in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = process.info.get("cmdline") or []
        except psutil.Error:  # pragma: no cover - the process died mid-scan
            continue
        if any(marker in part for part in cmdline):
            found.append(int(process.info["pid"]))
    return found


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_stops_the_server_and_leaves_no_child(
    signum: signal.Signals, tmp_path: Path
) -> None:
    """The server stops on SIGINT and on SIGTERM, and takes its children with it.

    A SEPARATE PROCESS, because the question is about ownership: the tool call
    runs a child, the signal arrives, and the child has to be gone when the
    server is.
    """
    port = _free_port()
    env = dict(os.environ)
    # The state directory follows HOME, so the run leaves nothing in the
    # caller's home and finds no token of its own.
    env["HOME"] = str(tmp_path)
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "chatgpt_use.cli",
            "mcp",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--cwd",
            str(tmp_path),
            "--profile",
            "full",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                assert server.poll() is None, "the server exited before it was reachable"
                time.sleep(0.05)
        else:  # pragma: no cover - the server never came up
            pytest.fail("the server did not start")

        answer: dict[str, Any] = {}

        def call() -> None:
            try:
                response = httpx.post(
                    f"http://127.0.0.1:{port}{remote.MCP_PATH}",
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "bash",
                            "arguments": {"command": f"sleep {MARKER}"},
                        },
                    },
                    timeout=60,
                )
                answer["status"] = response.status_code
            except Exception as exc:  # pragma: no cover - the shutdown closes it
                answer["error"] = repr(exc)

        caller = threading.Thread(target=call, daemon=True)
        caller.start()
        # The child exists: the call really is running when the signal lands.
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not _processes_with(MARKER):
            time.sleep(0.05)
        assert _processes_with(MARKER), "the tool call never started its child"

        os.kill(server.pid, signum)
        server.wait(timeout=60)

        # The child is gone: not killed a moment later, GONE.
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and _processes_with(MARKER):
            time.sleep(0.05)
        assert not _processes_with(MARKER), "the server left its child behind"
    finally:
        if server.poll() is None:  # pragma: no cover - only on a failure
            server.kill()
            server.wait(timeout=10)
