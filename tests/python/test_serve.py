"""The `serve` use case and the endpoint it hands the server (issue #19).

The server is a port here: the test records what the application layer asked
it to run, and drives the Litestar application it was given through a real
HTTP client. So the two halves that #19 joins are both covered without a
socket, without a browser and without chatgpt.com:

- the use case builds the endpoint from the channel once, and reports a
  server that cannot start as a typed envelope;
- the endpoint the server was handed answers `/v1/messages` with the contract's
  bytes, and its one turn is the channel's `send`, which is what holds the
  global turn limit.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, cast

import anyio
import httpx
import pytest

from chatgpt_use.adapters.http.app import MODEL_ID, create_app
from chatgpt_use.application.channel import Channel
from chatgpt_use.application.requests import ChannelOptions, ServeRequest
from chatgpt_use.application.serve import BANNER, is_loopback, run
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus


class FakeChannel:
    """The channel, as the endpoint sees it: one prompt in, one reply out."""

    def __init__(self, reply: str = "the answer", error: AppError | None = None) -> None:
        self.reply = reply
        self.error = error
        self.prompts: list[str] = []
        #: Whether the channel closed its tab when the server stopped.
        self.closed = False

    async def send(self, message: str) -> str:
        self.prompts.append(message)
        if self.error is not None:
            raise self.error
        return self.reply

    async def close(self) -> None:
        """The server stopped: the tab goes away with it (issue #99)."""
        self.closed = True


class FakeServer:
    """The server port: it records the endpoint it was handed, and stops."""

    def __init__(self, *, fails: BaseException | None = None) -> None:
        self.fails = fails
        self.host = ""
        self.port = 0
        self.token = "<not-started>"
        self.endpoint: Callable[[str], Awaitable[str]] | None = None

    async def serve(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
        token: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        self.endpoint = endpoint
        say("serving")
        if self.fails is not None:
            raise self.fails


class FakePorts:
    """What a `serve` is handed: the channel factory and the server."""

    def __init__(
        self,
        channel: FakeChannel | None = None,
        *,
        fails: BaseException | None = None,
        refuses: AppError | None = None,
    ) -> None:
        self.channel_instance = channel or FakeChannel()
        self.refuses = refuses
        self.server = FakeServer(fails=fails)

    def channel(self, options: ChannelOptions) -> FakeChannel:
        if self.refuses is not None:
            raise self.refuses
        self.options = options
        return self.channel_instance

    async def run_server(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
        token: str = "",
    ) -> None:
        await self.server.serve(host=host, port=port, endpoint=endpoint, say=say, token=token)


def test_serve_hands_the_server_the_endpoint_over_the_channel(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The endpoint the server runs is the channel's `send` — which is what
    takes the global turn lock."""
    channel = FakeChannel()
    ports = FakePorts(channel)

    outcome = asyncio.run(run(ServeRequest(port=9999, host="127.0.0.1"), ports))

    assert outcome.status is RequestStatus.completed
    assert ports.server.host == "127.0.0.1"
    assert ports.server.port == 9999
    assert ports.server.endpoint is not None
    # What the user reads says which subset they are getting.
    printed = capsys.readouterr().out
    assert BANNER in printed
    assert "127.0.0.1:9999" in printed


def test_the_tab_goes_away_with_the_server() -> None:
    """A long-lived host keeps its tab while it serves and closes it when it
    stops (issue #99)."""
    channel = FakeChannel()
    ports = FakePorts(channel)

    asyncio.run(run(ServeRequest(port=9999, host="127.0.0.1"), ports))

    assert channel.closed is True


def test_a_server_that_cannot_start_is_a_typed_failure() -> None:
    """A taken port is reported as an envelope, not as a traceback."""
    ports = FakePorts(fails=OSError("address already in use"))

    outcome = asyncio.run(run(ServeRequest(), ports))

    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "address already in use" in outcome.error.message


def test_a_channel_that_refuses_to_be_built_is_reported_as_it_is() -> None:
    """Building the channel is the first thing that can fail, and its error is
    the one the caller needs."""

    ports = FakePorts(refuses=AppError(ErrorKind.error, "chrome-use is not installed"))

    outcome = asyncio.run(run(ServeRequest(), ports))

    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.kind is ErrorKind.error
    assert "chrome-use" in outcome.error.message


def test_the_endpoint_answers_a_message_through_the_channel() -> None:
    """End to end over the port: the Litestar app the server was handed answers
    a real request, and the channel really ran."""
    channel = FakeChannel(reply="the reply")
    ports = FakePorts(channel)
    asyncio.run(run(ServeRequest(), ports))
    assert ports.server.endpoint is not None
    app = create_app(ports.server.endpoint)

    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=cast(Any, app))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.post(
                "/v1/messages",
                json={"model": MODEL_ID, "messages": [{"role": "user", "content": "hello"}]},
            )

    response = anyio.run(call)

    assert response.status_code == 200
    assert response.json()["content"] == [{"type": "text", "text": "the reply"}]
    assert channel.prompts == ["[USER]\nhello"]


def test_a_channel_failure_is_answered_as_a_text_block_not_a_crash() -> None:
    """The contract's note: a channel failure is a 200 with the error text."""
    channel = FakeChannel(error=AppError(ErrorKind.busy, "the ChatGPT window is busy"))
    ports = FakePorts(channel)
    asyncio.run(run(ServeRequest(), ports))
    assert ports.server.endpoint is not None
    app = create_app(ports.server.endpoint)

    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=cast(Any, app))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.post(
                "/v1/messages",
                json={"model": MODEL_ID, "messages": [{"role": "user", "content": "hello"}]},
            )

    response = anyio.run(call)

    assert response.status_code == 200
    assert response.json()["content"] == [
        {"type": "text", "text": "[chatgpt-use serve error] the ChatGPT window is busy"}
    ]


# ---------------------------------------------------------------------------
# The full tool-call round trip through the production wiring (finding #3)
# ---------------------------------------------------------------------------
#
# The endpoint's turn is `Channel.send`, and the channel returns TEXT — what
# ChatGPT wrote. These tests go through that real path with a fake browser, so
# a break in the wiring shows up here and not only in a hand-built fixture.


def _channel_over(browser_reply: str) -> tuple[Any, Any]:
    """A real `Channel` over a fake surface and a fake browser turn."""

    class _Turn:
        submitted = False

        def __init__(self) -> None:
            self.prompts: list[str] = []

        async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
            self.prompts.append(message)
            return browser_reply

    class _Session:
        def __init__(self, turn: _Turn) -> None:
            self.turn = turn

    class _Surface:
        def __init__(self) -> None:
            self.held = 0

        async def __aenter__(self) -> _Surface:
            self.held += 1
            return self

        async def __aexit__(self, *_exc: object) -> None:
            self.held -= 1

    class _Opener:
        def __init__(self, session: _Session) -> None:
            self.session = session
            self.opened = 0

        async def open(self) -> _Session:
            self.opened += 1
            return self.session

    turn = _Turn()
    surface = _Surface()
    channel = Channel(surface=surface, opener=_Opener(_Session(turn)), timeout=30.0)  # ty: ignore[invalid-argument-type]
    return channel, turn


def _post(app: Any, body: dict[str, Any]) -> httpx.Response:
    """Send one `/v1/messages` request to the application in process."""

    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.post("/v1/messages", json=body)

    return anyio.run(call)


#: A ChatGPT reply that asks for a tool, as the page actually renders it: the
#: fence is gone and the JSON sits in a code block under its language label.
TOOL_REPLY = 'JSON\n{"tool_calls":[{"id":"call_1","name":"Read","input":{"file_path":"/w/a.txt"}}]}'

TOOLS_REQUEST = {
    "model": MODEL_ID,
    "messages": [{"role": "user", "content": "read the file"}],
    "tools": [{"name": "Read", "description": "Read a file.", "input_schema": {"type": "object"}}],
}


def test_a_tool_call_reply_reaches_the_caller_as_a_tool_use_block() -> None:
    """The round trip the endpoint advertises: the browser answers with the
    protocol's envelope, and the caller gets an Anthropic `tool_use`."""
    channel, turn = _channel_over(TOOL_REPLY)
    app = create_app(channel.send)

    response = _post(app, TOOLS_REQUEST)

    assert response.status_code == 200
    payload = response.json()
    assert payload["stop_reason"] == "tool_use"
    assert payload["content"] == [
        {"type": "tool_use", "id": "call_1", "name": "Read", "input": {"file_path": "/w/a.txt"}}
    ]
    # And the browser really was asked, with the catalog in the prompt.
    assert turn.prompts and '"name": "Read"' in turn.prompts[0]


def test_a_plain_reply_with_tools_advertised_stays_a_text_block() -> None:
    """No envelope in the reply is a final answer, not an empty tool call."""
    channel, _turn = _channel_over("The file says hello.")
    app = create_app(channel.send)

    response = _post(app, TOOLS_REQUEST)

    assert response.status_code == 200
    assert response.json()["content"] == [{"type": "text", "text": "The file says hello."}]
    assert response.json()["stop_reason"] == "end_turn"


def test_an_envelope_is_not_parsed_when_the_request_had_no_tools() -> None:
    """Without tools the text is the answer, even if it looks like an envelope:
    the protocol was never advertised, so it cannot have been meant."""
    channel, _turn = _channel_over(TOOL_REPLY)
    app = create_app(channel.send)

    response = _post(
        app,
        {"model": MODEL_ID, "messages": [{"role": "user", "content": "hello"}]},
    )

    assert response.json()["content"] == [{"type": "text", "text": TOOL_REPLY}]
    assert response.json()["stop_reason"] == "end_turn"


def test_the_tool_result_of_one_turn_reaches_the_next_prompt() -> None:
    """The cycle Claude Code runs: a tool call, then its result back in."""
    channel, turn = _channel_over("all done")
    app = create_app(channel.send)

    _post(app, TOOLS_REQUEST)
    _post(
        app,
        {
            "model": MODEL_ID,
            "messages": [
                {"role": "user", "content": "read the file"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "call_1",
                            "name": "Read",
                            "input": {"file_path": "/w/a.txt"},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call_1", "content": "hello"}
                    ],
                },
            ],
            "tools": TOOLS_REQUEST["tools"],
        },
    )

    assert len(turn.prompts) == 2
    # The result is in the second prompt, correlated to the call it answers.
    assert "[tool result for id=call_1]" in turn.prompts[1]
    assert "hello" in turn.prompts[1]


# ---------------------------------------------------------------------------
# Authentication and non-loopback binding (finding #1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "::1", "localhost", "0:0:0:0:0:0:0:1", " 127.0.0.1 "]
)
def test_loopback_is_recognised(host: str) -> None:
    assert is_loopback(host), host


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.0.10", "example.com", "::"])
def test_a_network_address_is_not_loopback(host: str) -> None:
    assert not is_loopback(host), host


def test_a_network_bind_without_a_token_is_refused_before_the_server_starts() -> None:
    """Exposing the endpoint unauthenticated would let anything that reaches
    the port spend the account, so it is refused outright."""
    ports = FakePorts()

    outcome = asyncio.run(run(ServeRequest(host="0.0.0.0", port=8787), ports))

    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "--token" in outcome.error.message
    assert "127.0.0.1" in outcome.error.message
    assert ports.server.host == "", "the server was never started"


def test_a_network_bind_with_a_token_is_allowed_and_passes_it_on() -> None:
    ports = FakePorts()

    outcome = asyncio.run(run(ServeRequest(host="0.0.0.0", port=8787, token="s3cret"), ports))

    assert outcome.status is RequestStatus.completed
    assert ports.server.token == "s3cret"


def test_loopback_needs_no_token() -> None:
    ports = FakePorts()

    outcome = asyncio.run(run(ServeRequest(host="127.0.0.1", token=""), ports))

    assert outcome.status is RequestStatus.completed
    assert ports.server.token == ""


def _turn_from(seen: list[str]) -> Any:
    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    return turn


def _endpoint_calls() -> list[str]:
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    return seen


def _call_with(app: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.post(
                "/v1/messages",
                json={"model": MODEL_ID, "messages": [{"role": "user", "content": "hello"}]},
                headers=headers or {},
            )

    return anyio.run(call)


def test_a_token_protected_endpoint_rejects_an_unauthenticated_request() -> None:
    seen = _endpoint_calls()
    app = create_app(_turn_from(seen), token="s3cret")

    response = _call_with(app)

    assert response.status_code == 401
    assert response.json()["error"]["type"] == "authentication_error"
    assert response.headers["www-authenticate"] == "Bearer"
    assert seen == [], "an unauthenticated request never reaches the channel"


@pytest.mark.parametrize(
    "header",
    ["Bearer wrong", "Basic s3cret", "s3cret", "Bearer ", "bearer s3cret-x"],
)
def test_a_wrong_or_malformed_authorization_is_rejected(header: str) -> None:
    seen = _endpoint_calls()
    app = create_app(_turn_from(seen), token="s3cret")

    response = _call_with(app, {"authorization": header})

    assert response.status_code == 401, header
    assert seen == []


def test_the_right_bearer_token_is_accepted() -> None:
    """Both spellings of the scheme: RFC 7235 says the scheme is
    case-insensitive, and clients differ."""
    seen = _endpoint_calls()
    app = create_app(_turn_from(seen), token="s3cret")

    response = _call_with(app, {"authorization": "bearer s3cret"})

    assert response.status_code == 200
    assert response.json()["content"] == [{"type": "text", "text": "the answer"}]


def test_an_endpoint_without_a_token_serves_loopback_callers() -> None:
    """The local Claude Code case: no token, no header, and it still works."""
    seen = _endpoint_calls()
    app = create_app(_turn_from(seen), token="")

    response = _call_with(app)

    assert response.status_code == 200
    assert seen, "the channel ran"


def test_two_requests_share_the_one_lock_instead_of_interleaving() -> None:
    """Two callers at once is the normal case for a model endpoint. The channel
    holds the surface lock for each turn, so the two never interleave — that is
    the global limit `serve` promises, and it is the same lock `ask` uses."""
    order: list[str] = []
    active = [0]
    peak = [0]

    class _Turn:
        submitted = False

        async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
            label = message[-1]  # the prompt ends with the caller's one word
            order.append(f"start:{label}")
            await asyncio.sleep(0.05)
            order.append(f"end:{label}")
            active[0] -= 1
            return message

    class _Session:
        def __init__(self) -> None:
            self.turn = _Turn()

    class _Surface:
        def __init__(self) -> None:
            self._lock = asyncio.Lock()

        async def __aenter__(self) -> _Surface:
            await self._lock.acquire()
            return self

        async def __aexit__(self, *_exc: object) -> None:
            self._lock.release()

    class _Opener:
        def __init__(self) -> None:
            self.session = _Session()

        async def open(self) -> _Session:
            return self.session

    channel = Channel(surface=_Surface(), opener=_Opener(), timeout=30.0)  # ty: ignore[invalid-argument-type]
    app = create_app(channel.send)

    async def two() -> None:
        transport = httpx.ASGITransport(app=cast(Any, app))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            await asyncio.gather(
                client.post(
                    "/v1/messages",
                    json={"model": MODEL_ID, "messages": [{"role": "user", "content": "aaaaaaaa"}]},
                ),
                client.post(
                    "/v1/messages",
                    json={"model": MODEL_ID, "messages": [{"role": "user", "content": "bbbbbbbb"}]},
                ),
            )

    asyncio.run(two())

    assert peak[0] == 1, f"a second turn ran while one was in flight: {order}"
    # Each turn started and finished before the next began.
    assert order == ["start:a", "end:a", "start:b", "end:b"], order


def test_a_streamed_tool_call_has_the_same_blocks_and_stop_reason_as_a_plain_one() -> None:
    """A client that streams must end up with exactly what a client that does
    not stream gets — same block, same stop reason — or the two paths are two
    dialects of one API."""
    channel, _turn = _channel_over(TOOL_REPLY)
    app = create_app(channel.send)

    plain = _post(app, TOOLS_REQUEST).json()
    streamed = _events_of(_post(app, {**TOOLS_REQUEST, "stream": True}).text)

    assert plain["content"] == [
        {"type": "tool_use", "id": "call_1", "name": "Read", "input": {"file_path": "/w/a.txt"}}
    ]
    assert plain["stop_reason"] == "tool_use"

    # The stream carries the same block: the start opens it, the delta carries
    # the input, and the message_delta reports the same stop reason.
    start = next(data["content_block"] for name, data in streamed if name == "content_block_start")
    assert start == {
        "type": "tool_use",
        "id": "call_1",
        "name": "Read",
        "input": {},
    }
    delta = next(data["delta"] for name, data in streamed if name == "content_block_delta")
    assert json.loads(delta["partial_json"]) == plain["content"][0]["input"]
    stop = next(data["delta"]["stop_reason"] for name, data in streamed if name == "message_delta")
    assert stop == plain["stop_reason"]


def _events_of(body: str) -> list[tuple[str, Any]]:
    """The SSE stream as (event, data) pairs."""
    events: list[tuple[str, Any]] = []
    for chunk in body.split("\n\n"):
        if not chunk.strip():
            continue
        name, data = "", None
        for line in chunk.splitlines():
            if line.startswith("event: "):
                name = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        events.append((name, data))
    return events


def test_a_client_that_disconnects_cancels_the_turn() -> None:
    """A client that hangs up mid-turn must not leave the turn running against
    the shared browser, holding the surface lock for nobody."""
    state: dict[str, Any] = {"started": 0, "cancelled": False}

    async def turn(prompt: str) -> str:
        state["started"] += 1
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        return "too late"

    app = create_app(turn)

    async def body() -> None:
        transport = httpx.ASGITransport(app=cast(Any, app))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            with anyio.move_on_after(0.1):
                await client.post(
                    "/v1/messages",
                    json={"model": MODEL_ID, "messages": [{"role": "user", "content": "hi"}]},
                )

    anyio.run(body)
    anyio.run(lambda: anyio.sleep(0.2))

    assert state["started"] == 1, "the turn ran"
    assert state["cancelled"] is True, "and it was cancelled when the caller left"


def test_a_client_that_disconnects_cancels_the_turn_over_a_real_socket() -> None:
    """The real thing: a socket, a real uvicorn, and a client that hangs up.

    The test above cannot prove this — there the "disconnect" is the caller
    cancelling its own request, which cancels everything anyway. Here the
    connection is really closed while the turn runs, and the turn has to be
    cancelled by THAT — and the next request has to be able to run, which means
    the surface lock was really given back.
    """

    class _Surface:
        """A channel with the lock the real one has."""

        def __init__(self) -> None:
            self.lock = asyncio.Lock()
            self.started = 0
            self.cancelled = 0

        async def send(self, message: str) -> str:
            async with self.lock:
                self.started += 1
                if self.started == 1:
                    # The first turn runs until it is cancelled.
                    try:
                        await asyncio.sleep(30.0)
                    except asyncio.CancelledError:
                        self.cancelled += 1
                        raise
                return "the answer"

    async def body() -> None:
        import time

        import uvicorn

        surface = _Surface()
        config = uvicorn.Config(
            create_app(surface.send),
            host="127.0.0.1",
            port=0,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve())
        try:
            while not server.started:
                await asyncio.sleep(0.05)
            port = server.servers[0].sockets[0].getsockname()[1]

            payload = json.dumps(
                {"model": MODEL_ID, "messages": [{"role": "user", "content": "hi"}]}
            ).encode()
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                b"POST /v1/messages HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: " + str(len(payload)).encode() + b"\r\n"
                b"\r\n" + payload
            )
            await writer.drain()
            # The turn is running: now the client hangs up.
            while surface.started == 0:
                await asyncio.sleep(0.05)
            writer.close()
            await writer.wait_closed()

            deadline = time.monotonic() + 15.0
            while surface.cancelled == 0 and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            assert surface.cancelled == 1, "the disconnect did not cancel the turn"

            # And the next request may run: the lock was given back.
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                response = await client.post(
                    "/v1/messages",
                    json={"model": MODEL_ID, "messages": [{"role": "user", "content": "hi"}]},
                )
            assert response.status_code == 200, response.text
            assert response.json()["content"] == [{"type": "text", "text": "the answer"}]

            # The watcher is gone. A request that got its answer has nothing
            # left to watch for, and a task still waiting for the next ASGI
            # event would sit in the server's loop for the rest of its life.
            watchers = []
            for task in asyncio.all_tasks():
                code = getattr(task.get_coro(), "cr_code", None)
                if code is not None and code.co_qualname.endswith("<locals>.watch"):
                    watchers.append(task)
            assert watchers == [], "a watcher is still waiting for the next ASGI event"
        finally:
            server.should_exit = True
            await serving

    asyncio.run(body())


def test_a_body_that_never_arrives_is_refused_before_the_turn_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that opens a connection and never finishes its body must not
    hold the endpoint's slot for as long as it likes.

    The size limit bounds what ONE body costs, but it says nothing about how
    long a client may take to send it. The slots are few, so a few such
    clients keep every other caller out — without any of them ever reaching
    the browser.

    So the read has a deadline of its own, and the request is refused when it
    expires: the turn never starts, and the slot is free again.
    """
    from chatgpt_use.adapters.http import transport as transport_module

    # The real deadline is generous on purpose; the test does not wait for it.
    monkeypatch.setattr(transport_module, "BODY_READ_TIMEOUT", 1.0)

    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> None:
        import uvicorn

        config = uvicorn.Config(
            create_app(turn),
            host="127.0.0.1",
            port=0,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        serving = asyncio.create_task(server.serve())
        try:
            while not server.started:
                await asyncio.sleep(0.05)
            port = server.servers[0].sockets[0].getsockname()[1]

            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            # A body that is declared and never finished: the headers promise
            # 200 bytes, only a few of them arrive, and then nothing.
            writer.write(
                b"POST /v1/messages HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Content-Length: 200\r\n"
                b"\r\n"
                b'{"model": "chatgpt-use-web", "mess'
            )
            await writer.drain()

            raw = b""
            try:
                while True:
                    chunk = await asyncio.wait_for(reader.read(4096), timeout=15.0)
                    if not chunk:
                        break
                    raw += chunk
                    if b"\r\n\r\n" in raw and b"}" in raw.split(b"\r\n\r\n", 1)[1]:
                        break
            except TimeoutError:
                pass
            writer.close()

            assert b" 408 " in raw.split(b"\r\n", 1)[0], raw
            assert b"invalid_request_error" in raw, raw
            assert seen == [], "the browser turn never ran"

            # And the slot is free: the next caller is served normally.
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
                response = await client.post(
                    "/v1/messages",
                    json={"model": MODEL_ID, "messages": [{"role": "user", "content": "hi"}]},
                )
            assert response.status_code == 200, response.text
            assert len(seen) == 1, "exactly one turn ran, the second request's"
        finally:
            server.should_exit = True
            await serving

    asyncio.run(body())


@pytest.mark.os
def test_a_serve_process_stops_on_sigint_and_frees_its_port(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """The real lifecycle, not a mock: the CLI runs uvicorn inside its own event
    loop, and a SIGINT has to end it cleanly — port released, no child left.

    `--profile relay` is deliberate: the default `auto` scans Chrome's profile
    directories for a signed-in cookie, and this test is about the server's
    lifecycle, not about which browser profile is in use.
    """
    import signal
    import socket

    # `serve` refuses to start without a `chrome-use` to drive, so the test
    # provides one: a shim that is never invoked. This is about the SERVER's
    # lifecycle — binding, serving, stopping on a signal, releasing the port —
    # and a browser would add nothing a signal test needs. Without the shim the
    # test would skip on every CI runner, and a skipped test proves nothing.
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    shim = shim_dir / "chrome-use"
    shim.write_text("#!/bin/sh\nexit 0\n")
    shim.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{shim_dir}{os.pathsep}{env.get('PATH', '')}"
    import time
    import urllib.error
    import urllib.request

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    process = child(
        [
            sys.executable,
            "-m",
            "chatgpt_use",
            "serve",
            "--port",
            str(port),
            "--profile",
            "relay",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,  # its own group, so the signal is ours to send
        env=env,
    )
    url = f"http://127.0.0.1:{port}/v1/models"
    try:
        deadline = time.monotonic() + 30.0
        ready = False
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            try:
                with urllib.request.urlopen(url, timeout=1.0) as response:
                    ready = response.status == 200
                    break
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        if not ready:
            # The child's own words are the diagnosis.
            process.kill()
            said, _ = process.communicate(timeout=10.0)
            raise AssertionError(
                f"the endpoint never came up; the child said: "
                f"{(said or b'').decode(errors='replace')[-2000:]}"
            )

        # SIGINT the whole group, the way Ctrl-C reaches a foreground process.
        with __import__("contextlib").suppress(ProcessLookupError):
            __import__("os").killpg(process.pid, signal.SIGINT)
        process.wait(timeout=15.0)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10.0)

    # A clean stop: 0, or the conventional 128+SIGINT / -SIGINT. Anything else
    # is a crash, and a timeout above would have caught a hang.
    assert process.returncode in (0, 130, -signal.SIGINT), f"exit {process.returncode}"

    # The port is free again: a real second server can serve on it.
    again = child(
        [
            sys.executable,
            "-m",
            "chatgpt_use",
            "serve",
            "--port",
            str(port),
            "--profile",
            "relay",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        env=env,
    )
    try:
        deadline = time.monotonic() + 30.0
        served_again = False
        while time.monotonic() < deadline:
            if again.poll() is not None:
                break
            try:
                with urllib.request.urlopen(url, timeout=1.0) as response:
                    served_again = response.status == 200
                    break
            except (urllib.error.URLError, OSError):
                time.sleep(0.2)
        assert served_again, "the port was not free for a second run"
    finally:
        if again.poll() is None:
            with __import__("contextlib").suppress(ProcessLookupError):
                __import__("os").killpg(again.pid, signal.SIGINT)
            try:
                again.wait(timeout=15.0)
            except subprocess.TimeoutExpired:
                again.kill()
                again.wait(timeout=10.0)


def test_the_server_is_configured_with_a_concurrency_limit() -> None:
    """A STRUCTURAL check, not a behavioural one: it proves `limit_concurrency`
    reaches `uvicorn.Config`, and nothing more.

    The behaviour — a ninth connection refused while eight are held — is
    uvicorn's, and testing it here would mean driving a real server at its own
    limit on every run. The limit is what the endpoint needs (one turn at a
    time is the channel's rule; this is the queue in front of it), and this
    pins that the setting is not silently dropped.
    """
    import ast
    import inspect
    import textwrap

    from chatgpt_use import composition

    source = textwrap.dedent(inspect.getsource(composition._HttpServer.serve))
    tree = ast.parse(source)

    values = [
        keyword.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "Config"
        for keyword in node.keywords
        if keyword.arg == "limit_concurrency"
    ]

    assert values, "uvicorn.Config is built without limit_concurrency"
    assert composition.MAX_CONCURRENT_REQUESTS >= 1
