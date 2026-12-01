"""The caller-facing MCP server on stdio (issue #12).

`docs/contract/contract.json` → `mcp.stdio_server` is the arbiter: the
transport (newline-delimited JSON-RPC 2.0 on stdio), the methods, the error
codes and the shape of a tool result.

This module is the **protocol layer** of the adapter. It speaks JSON-RPC and
knows the tool catalog; it does not know how a turn is executed. What executes
a tool is injected (`ToolRunner`), because the browser channel lands with
#15 and the request layer with #16 — the protocol does not wait for them.

The Rust reference is `src/cmd/agent_mcp.rs`; this is its port, and the
protocol-level tests in `tests/python/test_mcp_protocol.py` drive this server
through the official MCP SDK client.

The wire is written against the frozen contract, not against a framework: the
contract fixes the exact error strings, the exact capabilities and the three
protocol versions, and a framework that negotiates its own versions cannot
reproduce them byte for byte. ADR 0001 wants the official SDK for the final
servers — #18 builds the MCP HTTP server on it and puts the browser channel
behind this wire; the protocol tests below stay valid either way.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from chatgpt_use import __version__
from chatgpt_use.domain.errors import RequestStatus

__all__ = [
    "PROGRESS_INTERVAL_SECS",
    "PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOLS",
    "McpStdioServer",
    "ToolRunner",
    "answer",
    "main",
    "serve_stdio",
]

#: The protocol version the server speaks, and the ones it accepts.
PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

#: `contract.json` → `mcp.stdio_server.progress.interval_secs`: how often the
#: server reports that it is still waiting.
PROGRESS_INTERVAL_SECS = 15

#: The instructions the server sends with `initialize`.
INSTRUCTIONS = (
    "Ask the user's ChatGPT web subscription (Plus/Pro) through their logged-in browser. "
    "One ask at a time; a second returns status busy. Every result is an envelope with a "
    "status; only status completed carries an answer. Long turns: pass a request_id, and if "
    "the call is lost use status / resume with it instead of asking again."
)

#: The tool catalog, transcribed from `contract.json` → `mcp.stdio_server`.
#:
#: The schemas are the frozen ones: the port has to serve the same tools with
#: the same arguments, and a test checks this list against the contract.
TOOLS: tuple[dict[str, Any], ...] = (
    {
        "name": "ask",
        "description": (
            "Send one prompt to ChatGPT in the user's browser and wait for the reply. "
            "Returns an envelope: status completed with result.text (or the validated value "
            "when output_schema is given), or a failure status with error.kind and "
            "error.submitted."
        ),
        "inputSchema": {
            "additionalProperties": False,
            "properties": {
                "context": {
                    "description": "Context text sent before the prompt.",
                    "type": "string",
                },
                "files": {
                    "description": "Paths whose contents are sent as context.",
                    "items": {"type": "string"},
                    "type": "array",
                },
                "images": {
                    "description": (
                        "Image paths (png, jpg, gif, webp) uploaded as attachments ChatGPT can see."
                    ),
                    "items": {"type": "string"},
                    "maxItems": 10,
                    "type": "array",
                },
                "model": {
                    "description": "instant | medium | high | extra high | pro, or a model name.",
                    "type": "string",
                },
                "output_schema": {
                    "description": (
                        "A self-contained JSON Schema; the reply must be one JSON value that "
                        "validates against it."
                    ),
                    "type": "object",
                },
                "project": {
                    "description": "ChatGPT Project to file the chat under; empty for none.",
                    "type": "string",
                },
                "prompt": {"minLength": 1, "type": "string"},
                "request_id": {
                    "description": (
                        "Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128)."
                    ),
                    "type": "string",
                },
                "timeout_secs": {
                    "maximum": 3600,
                    "minimum": 1,
                    "type": "integer",
                },
            },
            "required": ["prompt"],
            "type": "object",
        },
    },
    {
        "name": "status",
        "description": "Report a request from its receipt without touching the browser.",
        "inputSchema": {
            "additionalProperties": False,
            "properties": {
                "request_id": {
                    "description": (
                        "Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128)."
                    ),
                    "type": "string",
                }
            },
            "required": ["request_id"],
            "type": "object",
        },
    },
    {
        "name": "resume",
        "description": (
            "Wait for the reply of a request whose caller lost it, without sending anything again."
        ),
        "inputSchema": {
            "additionalProperties": False,
            "properties": {
                "output_schema": {
                    "description": (
                        "A self-contained JSON Schema; the reply must be one JSON value that "
                        "validates against it."
                    ),
                    "type": "object",
                },
                "request_id": {
                    "description": (
                        "Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128)."
                    ),
                    "type": "string",
                },
            },
            "required": ["request_id"],
            "type": "object",
        },
    },
    {
        "name": "cancel",
        "description": (
            "Stop a request's generation. Reports cancelled only once the conversation record "
            "confirms it."
        ),
        "inputSchema": {
            "additionalProperties": False,
            "properties": {
                "request_id": {
                    "description": (
                        "Caller-chosen id: letters, digits, '.', '_' or '-' (up to 128)."
                    ),
                    "type": "string",
                }
            },
            "required": ["request_id"],
            "type": "object",
        },
    },
)

#: What executes a tool call: the name, the arguments, and whether the call
#: was cancelled while it ran. It returns the envelope of the turn.
ToolRunner = Callable[[str, Mapping[str, Any], Callable[[], bool]], Mapping[str, Any]]

#: What writes a JSON-RPC notification to the transport.
Notify = Callable[[Mapping[str, Any]], None]


def unavailable_runner(
    name: str, arguments: Mapping[str, Any], cancelled: Callable[[], bool]
) -> Mapping[str, Any]:
    """The runner of a port that has no browser channel yet.

    Until the channel lands (#15), every tool answers with the envelope of a
    failure the contract names — never with a fake answer.
    """
    return {
        "status": str(RequestStatus.unavailable),
        "error": {
            "kind": "session_unavailable",
            "message": f"the {name} tool is not available yet: the browser channel lands with #15",
        },
    }


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    """A JSON-RPC error envelope."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _result(request_id: Any, result: Mapping[str, Any]) -> dict[str, Any]:
    """A JSON-RPC result envelope."""
    return {"jsonrpc": "2.0", "id": request_id, "result": dict(result)}


def _progress_token(params: Mapping[str, Any]) -> tuple[Any, str | None]:
    """The progress token of a call, and the problem with it, if any.

    `contract.json` → `mcp.stdio_server.progress.request`: the token lives in
    `params._meta.progressToken` and is a string or a number. Anything else is
    an invalid param.
    """
    meta = params.get("_meta")
    if meta is None:
        return None, None
    if not isinstance(meta, Mapping) or "progressToken" not in meta:
        return None, None
    token = meta["progressToken"]
    if isinstance(token, str) or (isinstance(token, int | float) and not isinstance(token, bool)):
        return token, None
    return None, "invalid progress token: it has to be a string or a number"


class McpStdioServer:
    """The MCP server, speaking JSON-RPC 2.0 over a stream of messages.

    The server is transport-agnostic on purpose: `handle` takes one message
    and returns the response (or `None` for a notification), so the protocol
    can be tested without a pipe, and `serve_stdio` puts it on stdio.
    """

    def __init__(
        self,
        runner: ToolRunner | None = None,
        *,
        notify: Notify | None = None,
        progress_interval: float = PROGRESS_INTERVAL_SECS,
    ) -> None:
        self._runner = runner or unavailable_runner
        self._notify = notify
        self._progress_interval = progress_interval
        # The calls that run right now, and the ones that were cancelled
        # while they ran. A cancellation of an id that is not running is a
        # no-op, as the MCP protocol says — so the set cannot grow forever.
        self._in_flight: set[Any] = set()
        self._cancelled: set[Any] = set()
        self._lock = threading.Lock()

    # -- the methods ---------------------------------------------------------

    def handle(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Answer one JSON-RPC message.

        `None` means the message was a notification: a notification is never
        answered.
        """
        if not isinstance(message, Mapping):
            return _error(None, -32600, "invalid request")
        request_id = message.get("id")
        method = message.get("method")
        # A message without an id and with a method is a notification: it is
        # never answered, not even with an error.
        is_notification = "id" not in message and method is not None
        if message.get("jsonrpc") != "2.0":
            return None if is_notification else _error(request_id, -32600, 'jsonrpc must be "2.0"')
        if not isinstance(method, str) or not method:
            return _error(request_id, -32600, "invalid request")
        params = message.get("params") or {}
        if not isinstance(params, Mapping):
            return None if is_notification else _error(request_id, -32602, "invalid params")

        if method == "initialize":
            return None if is_notification else _result(request_id, self._initialize(params))
        if method in ("notifications/initialized", "notifications/cancelled"):
            if method == "notifications/cancelled":
                self._cancel(params)
            return None
        if method == "ping":
            return None if is_notification else _result(request_id, {})
        if method == "tools/list":
            return None if is_notification else _result(request_id, {"tools": list(TOOLS)})
        if method == "tools/call":
            if is_notification:
                return None
            return self._call(request_id, params)
        return (
            None if is_notification else _error(request_id, -32601, f"method not found: {method}")
        )

    # -- the pieces ----------------------------------------------------------

    def _initialize(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """The handshake of the MCP protocol."""
        requested = params.get("protocolVersion")
        version = (
            requested
            if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS
            else PROTOCOL_VERSION
        )
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "chatgpt-use", "version": __version__},
            "instructions": INSTRUCTIONS,
        }

    def _cancel(self, params: Mapping[str, Any]) -> None:
        """`notifications/cancelled` stops the matching call, which then gets
        NO response.

        Only a call that is running can be stopped: a cancellation of an id
        that is not in flight is a no-op, and it is forgotten, so the ids of
        finished calls can be reused.
        """
        request_id = params.get("requestId")
        if request_id is None:
            return
        with self._lock:
            if request_id in self._in_flight:
                self._cancelled.add(request_id)

    def _is_cancelled(self, request_id: Any) -> bool:
        with self._lock:
            return request_id in self._cancelled

    def cancelled(self, request_id: Any) -> bool:
        """Was this call cancelled? A cancelled call gets NO response."""
        return self._is_cancelled(request_id)

    def begin(self, request_id: Any) -> None:
        """The call with this id starts running.

        The transport says it before it hands the call over, so a
        cancellation that arrives while the call waits for its worker is not
        lost.
        """
        with self._lock:
            self._in_flight.add(request_id)

    def forget(self, request_id: Any) -> None:
        """This id says nothing anymore: the call it named is over."""
        with self._lock:
            self._cancelled.discard(request_id)
            self._in_flight.discard(request_id)

    def _call(self, request_id: Any, params: Mapping[str, Any]) -> dict[str, Any] | None:
        """`tools/call`: the tool result, or the error the contract names.

        `None` means the call was cancelled: a cancelled call gets NO
        response.
        """
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _error(request_id, -32602, "tools/call: missing required param 'name'")
        tool = next((tool for tool in TOOLS if tool["name"] == name), None)
        if tool is None:
            return _error(request_id, -32602, f"tools/call: unknown tool '{name}'")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, Mapping):
            return _error(request_id, -32602, f"invalid arguments for {name}: not an object")
        problem = _invalid_argument(tool, arguments)
        if problem is not None:
            return _error(request_id, -32602, f"invalid arguments for {name}: {problem}")
        token, token_problem = _progress_token(params)
        if token_problem is not None:
            return _error(request_id, -32602, f"tools/call: {token_problem}")

        stop = threading.Event()
        ticker = self._start_progress(token, stop)
        self.begin(request_id)
        try:
            envelope = dict(self._runner(name, arguments, lambda: self._is_cancelled(request_id)))
        finally:
            stop.set()
            if ticker is not None:
                ticker.join(timeout=1)
        if self.cancelled(request_id):
            # The call was stopped: it is never answered, and its id is free
            # again for the next request.
            self.forget(request_id)
            return None
        self.forget(request_id)
        text = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        status = envelope.get("status")
        return _result(
            request_id,
            {
                "content": [{"type": "text", "text": text}],
                "isError": status != str(RequestStatus.completed),
                "structuredContent": envelope,
            },
        )

    def _start_progress(self, token: Any, stop: threading.Event) -> threading.Thread | None:
        """The thread that reports the progress of a call, if it is asked to.

        `contract.json` → `mcp.stdio_server.progress`: the server sends
        `notifications/progress` every `interval_secs` while the call runs,
        but only when the caller asked for it with a progress token.
        """
        notify = self._notify
        if token is None or notify is None:
            return None
        ticker = threading.Thread(
            target=self._report_progress,
            args=(token, stop, notify),
            name="mcp-progress",
            daemon=True,
        )
        ticker.start()
        return ticker

    def _report_progress(self, token: Any, stop: threading.Event, notify: Notify) -> None:
        """The progress notifications of one call."""
        count = 0
        started = time.monotonic()
        while not stop.wait(self._progress_interval):
            count += 1
            elapsed = max(1, round(time.monotonic() - started))
            notify(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "message": f"waiting for ChatGPT ({elapsed}s)",
                        "progress": count,
                        "progressToken": token,
                    },
                }
            )


def _invalid_argument(tool: Mapping[str, Any], arguments: Mapping[str, Any]) -> str | None:
    """The first argument problem, in the words of the contract."""
    schema = tool.get("inputSchema") or {}
    properties = schema.get("properties") or {}
    if schema.get("additionalProperties") is False:
        for key in arguments:
            if key not in properties:
                return f'unknown argument "{key}"'
    for key in schema.get("required") or []:
        if key not in arguments:
            return f'missing required argument "{key}"'
    return None


def answer(server: McpStdioServer, message: Mapping[str, Any]) -> dict[str, Any] | None:
    """The response of one message — or `None` when there must be none.

    A notification is never answered, and a cancelled call gets NO response:
    neither the one that was cancelled before it started, nor the one that was
    cancelled while it ran.
    """
    request_id = message.get("id") if isinstance(message, Mapping) else None
    if request_id is not None and server.cancelled(request_id):
        # The call was cancelled before it started: it is not answered, and
        # the id is free again.
        server.forget(request_id)
        return None
    return server.handle(message)


def serve_stdio(server: McpStdioServer | None = None) -> None:
    """Serve the MCP protocol on stdio until the input ends.

    stdout carries JSON lines only — the transport the contract fixes.

    A tool call runs in a worker, so the reader keeps reading while it runs:
    a `notifications/cancelled` that arrives meanwhile stops the call, and the
    cancelled call gets NO response.
    """
    write_lock = threading.Lock()
    workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-tool")

    def write(response: Mapping[str, Any]) -> None:
        with write_lock:
            sys.stdout.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()

    # The server writes its progress notifications to the same stream.
    server = server or McpStdioServer(notify=write)

    def run_call(message: Mapping[str, Any]) -> None:
        response = answer(server, message)
        if response is not None:
            write(response)

    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                write(_error(None, -32700, "parse error"))
                continue
            if not isinstance(message, Mapping):
                write(_error(None, -32600, "invalid request"))
                continue
            if message.get("method") == "tools/call" and "id" in message:
                # The call starts running now, so a cancellation that arrives
                # before the worker picks it up is not lost.
                server.begin(message.get("id"))
                workers.submit(run_call, message)
                continue
            response = answer(server, message)
            if response is not None:
                write(response)
    finally:
        workers.shutdown(wait=True)


def main() -> None:
    """`python -m chatgpt_use.adapters.mcp.server` — the server on stdio."""
    serve_stdio()


if __name__ == "__main__":
    main()
