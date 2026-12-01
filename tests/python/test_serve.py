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
from collections.abc import Awaitable, Callable
from typing import Any, cast

import anyio
import httpx
import pytest

from chatgpt_use.adapters.http.app import MODEL_ID, create_app
from chatgpt_use.application.requests import ChannelOptions, ServeRequest
from chatgpt_use.application.serve import BANNER, run
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus


class FakeChannel:
    """The channel, as the endpoint sees it: one prompt in, one reply out."""

    def __init__(self, reply: str = "the answer", error: AppError | None = None) -> None:
        self.reply = reply
        self.error = error
        self.prompts: list[str] = []

    async def send(self, message: str) -> str:
        self.prompts.append(message)
        if self.error is not None:
            raise self.error
        return self.reply


class FakeServer:
    """The server port: it records the endpoint it was handed, and stops."""

    def __init__(self, *, fails: BaseException | None = None) -> None:
        self.fails = fails
        self.host = ""
        self.port = 0
        self.endpoint: Callable[[str], Awaitable[str]] | None = None

    async def serve(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
    ) -> None:
        self.host = host
        self.port = port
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
    ) -> None:
        await self.server.serve(host=host, port=port, endpoint=endpoint, say=say)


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
