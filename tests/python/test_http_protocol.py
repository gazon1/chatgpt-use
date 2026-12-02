"""The Anthropic-compatible endpoint, driven by a real HTTP client (issue #12).

The protocol-level tests of issue #12 are not assertions about a fixture:
they send real requests to the endpoint and read real responses. The client
is `httpx`, so the endpoint has to speak the wire a real Anthropic client
speaks — the routes, the message body, the error bodies and the SSE stream.

The client talks to the ASGI application in process: that is the endpoint
without a socket, which is what the adapter ships as.

Nothing here touches chatgpt.com: the turn answers with a fixed reply.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, cast

import anyio
import httpx
import pytest

from chatgpt_use.adapters.http.app import (
    MAX_BODY_BYTES,
    MESSAGE_ID,
    MODEL_ID,
    create_app,
    sse_body,
)
from chatgpt_use.domain.errors import AppError, ErrorKind

#: What a message id looks like: the prefix plus the response's own counter.
ID_PATTERN = re.compile(r"msg_[0-9a-f]{16}")

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
SERVE = CONTRACT["serve"]["endpoint"]

#: The request the Anthropic clients send.
REQUEST = {"model": MODEL_ID, "messages": [{"role": "user", "content": "hello"}]}


def _turn(reply: str) -> Any:
    """A turn that always answers the same thing."""

    async def turn(prompt: str) -> str:
        return reply

    return turn


def _failing_turn(message: str) -> Any:
    """A turn whose channel fails."""

    async def turn(prompt: str) -> str:
        raise AppError(ErrorKind.busy, message)

    return turn


def _transport(app: Any) -> httpx.ASGITransport:
    """An in-process transport for the application.

    The cast is for httpx: its `ASGITransport` is annotated against its own
    private ASGI protocol, and a Litestar application satisfies ASGI without
    satisfying that annotation. The cast is about the annotation only — the
    object really is an ASGI callable, and the server below proves it.
    """
    return httpx.ASGITransport(app=cast(Any, app))


async def _call(
    body: Any, *, turn: Any = None, method: str = "POST", path: str = "/v1/messages"
) -> httpx.Response:
    """Send one request to the endpoint and return the response."""
    app = create_app(turn if turn is not None else _turn("the answer"))
    transport = _transport(app)
    async with httpx.AsyncClient(transport=transport, base_url="http://chatgpt-use.test") as client:
        return await client.request(method, path, json=body)


def _pinned(value: Any) -> Any:
    """The contract's example with its message id replaced by the pinned one.

    `contract.json` shows the FIRST id, `msg_0000000000000001`; every response
    carries its own, so a comparison against the contract is about the shape
    and never about that literal.
    """
    if isinstance(value, dict):
        return {key: _pinned(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_pinned(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_pinned(item) for item in value)
    if isinstance(value, str) and ID_PATTERN.fullmatch(value):
        return MESSAGE_ID
    return value


def _run(body: Any) -> Any:
    """Run an async test body: no async plugin, just anyio."""
    return anyio.run(body)


def test_the_models_route_answers_with_the_contract_body() -> None:
    """`GET /v1/models` is the route the contract fixes."""
    response = _run(lambda: _call(None, method="GET", path="/v1/models"))
    assert response.status_code == 200
    assert response.json() == SERVE["routes"][0]["body"]


def test_the_messages_route_answers_with_the_contract_message() -> None:
    """`POST /v1/messages` answers with the Anthropic message of the contract."""

    async def body() -> httpx.Response:
        return await _call(REQUEST)

    response = _run(body)
    assert response.status_code == 200
    assert _pinned(response.json()) == SERVE["response"]["text"]


def test_the_system_text_and_the_messages_become_one_prompt() -> None:
    """The request is turned into one prompt for the channel."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(
            {
                "model": MODEL_ID,
                "system": "be brief",
                "messages": [{"role": "user", "content": "hello"}],
            },
            turn=turn,
        )

    _run(body)
    assert seen == ["be brief\n\n[USER]\nhello"]


def test_the_transcript_keeps_the_roles_of_the_messages() -> None:
    """A multi-turn request stays a transcript: who said what is visible.

    Without the roles the assistant's answer and the next instruction of the
    user are the same kind of text, and the channel cannot tell them apart.
    """
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(
            {
                "model": MODEL_ID,
                "messages": [
                    {"role": "user", "content": "the question"},
                    {"role": "assistant", "content": "the answer"},
                    {"role": "user", "content": "the next question"},
                ],
            },
            turn=turn,
        )

    _run(body)
    assert seen == ["[USER]\nthe question\n\n[ASSISTANT]\nthe answer\n\n[USER]\nthe next question"]


def test_a_tool_block_of_a_message_reaches_the_channel() -> None:
    """A tool call and its result are part of the transcript."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(
            {
                "model": MODEL_ID,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "call_1",
                                "name": "read_file",
                                "input": {"path": "a.txt"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "call_1", "content": "the file"}
                        ],
                    },
                ],
            },
            turn=turn,
        )

    _run(body)
    assert "read_file" in seen[0]
    assert "the file" in seen[0]


def test_a_body_that_is_too_large_is_a_bad_request() -> None:
    """The endpoint does not buffer a body without a limit."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(
            {
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": "x" * (MAX_BODY_BYTES + 1)}],
            },
            turn=turn,
        )

    response = _run(body)
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert seen == []


def test_the_tools_are_advertised_in_the_prompt() -> None:
    """The tools reach the channel through the text tool protocol."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(
            {
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": "hello"}],
                "tools": [
                    {
                        "name": "read_file",
                        "description": "Read a file.",
                        "input_schema": {"type": "object"},
                    }
                ],
            },
            turn=turn,
        )

    _run(body)
    assert "read_file" in seen[0]
    assert "Read a file." in seen[0]


def test_the_prompt_carries_the_whole_tool_protocol() -> None:
    """The prompt names the schemas and the rules, not only the tool names.

    A catalog without the input schema cannot produce a valid call: the model
    does not know what the arguments are. And without the rules the answer is
    prose, not the fenced JSON block the controller parses.
    """
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(
            {
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": "read the file"}],
                "tools": [
                    {
                        "name": "read_file",
                        "description": "Read a file.",
                        "input_schema": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}},
                            "required": ["path"],
                        },
                    }
                ],
            },
            turn=turn,
        )

    _run(body)
    prompt = seen[0]
    # The catalog: the name, the description and the schema of the input.
    assert '"name": "read_file"' in prompt
    assert '"description": "Read a file."' in prompt
    assert '"input_schema"' in prompt
    assert '"path"' in prompt
    # The rules: the envelope and how it is written.
    assert '"tool_calls"' in prompt
    assert "```json" in prompt


def test_the_protocol_prompt_names_the_task_of_the_request() -> None:
    """The protocol is built around the last message of the user."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(
            {
                "model": MODEL_ID,
                "messages": [
                    {"role": "user", "content": "the first question"},
                    {"role": "assistant", "content": "the answer"},
                    {"role": "user", "content": "the task to accomplish"},
                ],
                "tools": [
                    {
                        "name": "read_file",
                        "description": "Read a file.",
                        "input_schema": {"type": "object"},
                    }
                ],
            },
            turn=turn,
        )

    _run(body)
    assert "Task to accomplish:\n\nthe task to accomplish" in seen[0]


def test_a_body_that_is_not_json_is_a_bad_request() -> None:
    """A body the endpoint cannot parse is the bad request of the contract."""
    app = create_app(_turn("the answer"))
    transport = _transport(app)

    async def body() -> httpx.Response:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://chatgpt-use.test"
        ) as client:
            return await client.post(
                "/v1/messages",
                content=b"this is not json",
                headers={"content-type": "application/json"},
            )

    response = _run(body)
    assert response.status_code == 400
    payload = response.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "invalid_request_error"
    assert payload["error"]["message"].startswith("Failed to parse request body: ")


def test_a_request_without_a_model_is_a_bad_request() -> None:
    """`model` is required by the contract."""
    response = _run(lambda: _call({"messages": [{"role": "user", "content": "hello"}]}))
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def _bad_request(body: Any) -> httpx.Response:
    """Send a body the endpoint has to refuse."""
    return _run(lambda: _call(body))


def test_a_request_with_malformed_messages_is_a_bad_request() -> None:
    """`messages` is an array of messages: a string is not one."""
    response = _bad_request({"model": MODEL_ID, "messages": "invalid"})
    assert response.status_code == 400
    payload = response.json()
    assert payload["type"] == "error"
    assert payload["error"]["type"] == "invalid_request_error"
    assert payload["error"]["message"].startswith("Failed to parse request body: ")


def test_a_message_without_a_role_is_a_bad_request() -> None:
    """Every message carries a role and a content."""
    response = _bad_request({"model": MODEL_ID, "messages": [{"content": "hello"}]})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_a_message_with_a_content_that_is_not_text_is_a_bad_request() -> None:
    """The content of a message is a string or an array of blocks."""
    response = _bad_request({"model": MODEL_ID, "messages": [{"role": "user", "content": 42}]})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_an_unknown_field_is_ignored() -> None:
    """`contract.json` → `serve.endpoint.request.unknown_fields`: ignored."""
    response = _run(
        lambda: _call(
            {
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": "hello"}],
                "unknown_field": "ignored",
            }
        )
    )
    assert response.status_code == 200
    assert _pinned(response.json()) == SERVE["response"]["text"]


# -- the types of the wire ---------------------------------------------------


def test_a_coerced_field_is_a_bad_request() -> None:
    """The types the wire names are the types the endpoint accepts.

    `stream` is a bool: the string "true" is not one, and the endpoint does
    not guess what the caller meant.
    """
    response = _bad_request({**REQUEST, "stream": "true"})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_a_model_that_is_not_a_string_is_a_bad_request() -> None:
    """`model` is a string: a number is not one."""
    response = _bad_request({**REQUEST, "model": 42})
    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_a_message_with_content_blocks_is_accepted() -> None:
    """The content of a message is a string or an array of blocks."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(
        lambda: _call(
            {
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "hello"}]}],
            },
            turn=turn,
        )
    )
    assert response.status_code == 200
    assert seen == ["[USER]\nhello"]


def test_an_unknown_endpoint_is_a_not_found() -> None:
    """The 404 route of the contract."""
    response = _run(lambda: _call(None, method="GET", path="/nope"))
    assert response.status_code == 404
    assert response.json() == SERVE["routes"][2]["body"]


def test_a_channel_failure_is_a_message_with_the_error_text() -> None:
    """A channel failure is a 200 with an explanatory text block."""

    async def body() -> httpx.Response:
        return await _call(REQUEST, turn=_failing_turn("the ChatGPT window is busy"))

    response = _run(body)
    assert response.status_code == 200
    assert _pinned(response.json()) == SERVE["response"]["error"]


def test_a_tool_use_answer_is_a_tool_use_message() -> None:
    """A tool use among the content blocks is the tool-use shape."""

    async def turn(prompt: str) -> list[dict[str, Any]]:
        return [
            {
                "type": "tool_use",
                "id": "call_1",
                "name": "read_file",
                "input": {"path": "src/main.rs"},
            }
        ]

    async def body() -> httpx.Response:
        return await _call(REQUEST, turn=turn)

    response = _run(body)
    assert response.status_code == 200
    payload = response.json()
    assert payload["stop_reason"] == "tool_use"
    assert payload["content"] == SERVE["response"]["tool_use"]["content"]
    assert ID_PATTERN.fullmatch(payload["id"]), payload["id"]


def _events(body: str) -> list[tuple[str, Any]]:
    """The SSE stream as a list of (event, data) pairs."""
    events: list[tuple[str, Any]] = []
    for chunk in body.split("\n\n"):
        if not chunk.strip():
            continue
        name = ""
        data: Any = None
        for line in chunk.splitlines():
            if line.startswith("event: "):
                name = line[len("event: ") :]
            elif line.startswith("data: "):
                data = json.loads(line[len("data: ") :])
        events.append((name, data))
    return events


def test_the_sse_stream_has_the_events_of_the_contract_in_order() -> None:
    """`stream: true` answers with the SSE stream of the contract."""

    async def body() -> httpx.Response:
        return await _call({**REQUEST, "stream": True})

    response = _run(body)
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream"
    names = [name for name, _ in _events(response.text)]
    assert names == SERVE["sse"]["events"]
    assert _pinned(_events(response.text)) == _events(SERVE["sse"]["body"])


def test_the_sse_stream_carries_a_tool_use() -> None:
    """A streamed tool use carries its input as JSON pieces."""

    async def turn(prompt: str) -> list[dict[str, Any]]:
        return [
            {
                "type": "tool_use",
                "id": "call_1",
                "name": "read_file",
                "input": {"path": "src/main.rs"},
            }
        ]

    async def body() -> httpx.Response:
        return await _call({**REQUEST, "stream": True}, turn=turn)

    response = _run(body)
    assert response.status_code == 200
    events = _events(response.text)
    assert [name for name, _ in events] == [
        "message_start",
        "content_block_start",
        "ping",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    start = events[1][1]["content_block"]
    assert start == {"type": "tool_use", "id": "call_1", "name": "read_file", "input": {}}
    delta = events[3][1]["delta"]
    assert delta["type"] == "input_json_delta"
    assert json.loads(delta["partial_json"]) == {"path": "src/main.rs"}
    assert events[5][1]["delta"]["stop_reason"] == "tool_use"


def test_the_sse_body_is_the_body_of_the_contract() -> None:
    """The stream the endpoint writes is the one the contract spells out."""
    assert _events(sse_body("the answer")) == _events(SERVE["sse"]["body"])


# -- the shapes a real Claude Code sends (#19) -------------------------------

#: A Claude Code request body, reduced to the fields the endpoint reads: the
#: system prompt as blocks, a tool schema, and the transcript with an assistant
#: tool call and its result. This is the shape the adapter must survive — not
#: an Anthropic API conformance suite, and deliberately not one: only the
#: supported subset is advertised.
CLAUDE_CODE_REQUEST = {
    "model": MODEL_ID,
    "max_tokens": 32000,
    "temperature": 1,
    "system": [
        {"type": "text", "text": "You are Claude Code, Anthropic's official CLI for Claude."},
        {
            "type": "text",
            "text": "Today's date is 2026-12-01.",
            "cache_control": {"type": "ephemeral"},
        },
    ],
    "tools": [
        {
            "name": "Read",
            "description": "Reads a file from the local filesystem.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "file_path": {"type": "string", "description": "The absolute path"},
                    "limit": {"type": "number"},
                },
                "required": ["file_path"],
            },
        },
        {
            "name": "Bash",
            "description": "Runs a shell command.",
            "input_schema": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    ],
    "messages": [
        {"role": "user", "content": [{"type": "text", "text": "read src/main.rs"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "I'll read it."},
                {
                    "type": "tool_use",
                    "id": "call_1",
                    "name": "Read",
                    "input": {"file_path": "/w/src/main.rs"},
                },
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "fn main() {}"}
            ],
        },
    ],
    "stream": False,
}


def test_a_claude_code_body_is_accepted_and_becomes_one_prompt() -> None:
    """The body a real client sends is read, and its whole transcript reaches
    the channel — the tool call and its result included."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call(CLAUDE_CODE_REQUEST, turn=turn)

    response = _run(body)

    assert response.status_code == 200
    assert _pinned(response.json()) == SERVE["response"]["text"]
    prompt = seen[0]
    # The system blocks, in order.
    assert "You are Claude Code" in prompt
    assert "Today's date is 2026-12-01." in prompt
    # The transcript, with the roles kept and the tool blocks preserved.
    assert "[USER]\nread src/main.rs" in prompt
    assert "[ASSISTANT]" in prompt
    assert "Read" in prompt and "call_1" in prompt
    assert "fn main() {}" in prompt
    # The tool schemas, so a call can be produced at all.
    assert '"file_path"' in prompt


def test_the_sampling_controls_of_a_claude_code_body_are_not_forwarded() -> None:
    """`max_tokens`, `temperature` and the rest cannot be honoured behind a
    browser chat, so they are ignored and documented — not silently applied to
    a prompt they do not belong to."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call({**CLAUDE_CODE_REQUEST, "temperature": 0.2, "max_tokens": 7}, turn=turn)

    assert _run(body).status_code == 200
    assert "0.2" not in seen[0]
    assert "max_tokens" not in seen[0]


@pytest.mark.parametrize("field", sorted(SERVE["request"]["ignored_fields"]))
def test_every_field_the_contract_calls_ignored_is_ignored_rather_than_refused(field: str) -> None:
    """A client may send a field the endpoint cannot honour: it is accepted and
    ignored, not refused. The contract names the fields and says why."""
    ignored = SERVE["request"]["ignored_fields"]
    response = _run(lambda: _call({**REQUEST, field: [1, 2, 3]}))
    assert response.status_code == 200, ignored[field]
    assert ignored[field].strip(), field


def test_the_streamed_claude_code_body_is_still_the_contract_stream() -> None:
    """`stream: true` on a real body answers with the same events as the
    contract — the adapter's stream is not a second dialect."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    async def body() -> httpx.Response:
        return await _call({**CLAUDE_CODE_REQUEST, "stream": True}, turn=turn)

    response = _run(body)

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/event-stream"
    assert _pinned(_events(response.text)) == _events(SERVE["sse"]["body"])
    assert seen, "the channel ran before the events were written"


# -- one gate over the whole surface, and one identity per reply -------------


def _get_models(app: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=cast(Any, app))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.get("/v1/models", headers=headers or {})

    return anyio.run(call)


def test_a_protected_endpoint_protects_its_catalogue_too() -> None:
    """`/v1/models` is part of the protected surface: a client whose token is
    wrong must not get a success from one route and a 401 from another."""
    app = create_app(_turn("the answer"), token="s3cret")

    assert _get_models(app).status_code == 401
    assert _get_models(app, {"authorization": "Bearer wrong"}).status_code == 401
    assert _get_models(app, {"authorization": "Basic s3cret"}).status_code == 401
    ok = _get_models(app, {"authorization": "Bearer s3cret"})
    assert ok.status_code == 200
    assert ok.json()["data"][0]["id"] == SERVE["routes"][0]["body"]["data"][0]["id"]


def test_the_catalogue_is_open_on_an_unprotected_endpoint() -> None:
    app = create_app(_turn("the answer"), token="")

    assert _get_models(app).status_code == 200


def test_the_reply_echoes_the_model_the_caller_asked_for() -> None:
    """A client matches a reply to its request by `model`; answering with a
    different name is how it decides it was served by something else."""
    asked = "chatgpt-use-web"

    async def body() -> httpx.Response:
        return await _call({**REQUEST, "model": asked})

    payload = _run(body).json()

    assert payload["model"] == asked
    assert _pinned(payload)["content"] == SERVE["response"]["text"]["content"]


def test_the_streamed_reply_echoes_the_model_too() -> None:
    async def body() -> httpx.Response:
        return await _call({**REQUEST, "model": "chatgpt-use-web", "stream": True})

    events = _events(_run(body).text)

    assert events[0][1]["message"]["model"] == "chatgpt-use-web"


def test_every_reply_carries_its_own_message_id() -> None:
    """Two requests must never be one message to a client, a log or a trace."""
    first = _run(lambda: _call(REQUEST, turn=_turn("the answer")))
    second = _run(lambda: _call(REQUEST, turn=_turn("the answer")))

    assert ID_PATTERN.fullmatch(first.json()["id"])
    assert first.json()["id"] != second.json()["id"]


def test_one_reply_uses_one_id_throughout_its_stream() -> None:
    """The id in `message_start` is the id the client tracks for the whole
    stream, so it cannot change between events."""

    async def body() -> httpx.Response:
        return await _call({**REQUEST, "stream": True})

    events = _events(_run(body).text)
    ids = [data["message"]["id"] for name, data in events if name == "message_start"]

    assert len(ids) == 1
    assert ID_PATTERN.fullmatch(ids[0])


# -- the request body is checked against what this endpoint really supports ---


@pytest.mark.parametrize(
    ("label", "body"),
    [
        (
            "an image block",
            {
                "model": MODEL_ID,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "look"},
                            {"type": "image", "source": {"type": "base64", "data": "x"}},
                        ],
                    }
                ],
            },
        ),
        (
            "a document block",
            {
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": [{"type": "document", "source": {}}]}],
            },
        ),
        (
            "an unknown role",
            {"model": MODEL_ID, "messages": [{"role": "system", "content": "x"}]},
        ),
        ("no messages", {"model": MODEL_ID, "messages": []}),
        (
            "a text block that is not text",
            {
                "model": MODEL_ID,
                "messages": [{"role": "user", "content": [{"type": "text", "text": 42}]}],
            },
        ),
        (
            "content that is not a string or blocks",
            {"model": MODEL_ID, "messages": [{"role": "user", "content": 42}]},
        ),
    ],
)
def test_a_request_outside_the_supported_subset_is_a_bad_request(
    label: str, body: dict[str, Any]
) -> None:
    """A block this endpoint cannot carry is REFUSED, not dropped: an image
    that vanished before the prompt would have the model answer a different
    question, and the caller could not tell."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(lambda: _call(body, turn=turn))

    assert response.status_code == 400, label
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert seen == [], "nothing reached the channel"


def test_the_refusal_says_which_block_type_is_unsupported() -> None:
    """The caller has to be able to fix the request, so the message names the
    kind it could not carry."""
    body = {
        "model": MODEL_ID,
        "messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}],
    }

    response = _run(lambda: _call(body))

    message = response.json()["error"]["message"]
    assert "image" in message
    assert "text" in message and "tool_use" in message and "tool_result" in message


def test_a_tool_schema_that_does_not_fit_the_arguments_keeps_the_reply_as_text() -> None:
    """Through the whole endpoint: the model asks for a call the caller's own
    tool would reject, so the caller gets the model's words instead."""
    tools = [
        {
            "name": "Read",
            "description": "Read a file.",
            "input_schema": {
                "type": "object",
                "required": ["file_path"],
                "properties": {"file_path": {"type": "string"}},
            },
        }
    ]
    reply = 'JSON\n{"tool_calls":[{"id":"c1","name":"Read","input":{"file_path":123}}]}'

    async def turn(prompt: str) -> str:
        return reply

    response = _run(lambda: _call({**REQUEST, "tools": tools}, turn=turn))

    assert response.status_code == 200
    payload = response.json()
    assert payload["stop_reason"] == "end_turn"
    assert payload["content"] == [{"type": "text", "text": reply}]


def test_the_advertised_tool_schema_survives_request_validation() -> None:
    """The schema a caller sends is the one the calls are checked against and
    the model is shown. A validator that returns its own verdict instead of the
    value would silently replace it — and every call would then fail to match."""
    from chatgpt_use.adapters.http.anthropic import MessagesRequest

    schema = {
        "type": "object",
        "required": ["file_path"],
        "properties": {"file_path": {"type": "string"}},
    }
    request = MessagesRequest.model_validate(
        {
            "model": MODEL_ID,
            "messages": [{"role": "user", "content": "x"}],
            "tools": [{"name": "Read", "description": "d", "input_schema": schema}],
        }
    )

    assert request.tools is not None
    assert request.tools[0].input_schema == schema


def test_a_schema_that_is_not_an_object_is_a_bad_request() -> None:
    """Arguments are an object, so a schema for anything else cannot describe
    them."""
    response = _run(
        lambda: _call(
            {
                **REQUEST,
                "tools": [{"name": "Read", "input_schema": {"type": "string"}}],
            }
        )
    )

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


# -- the catalog is validated before the browser is touched ------------------


@pytest.mark.parametrize(
    ("label", "tools"),
    [
        (
            "a duplicated name",
            [
                {"name": "Read", "input_schema": {"type": "object"}},
                {"name": "Read", "input_schema": {"type": "object"}},
            ],
        ),
        ("a nameless tool", [{"name": "", "input_schema": {"type": "object"}}]),
        ("an invalid schema", [{"name": "Read", "input_schema": {"type": "not-a-type"}}]),
        (
            "a remote $ref",
            [
                {
                    "name": "Read",
                    "input_schema": {
                        "type": "object",
                        "properties": {"a": {"$ref": "http://127.0.0.1:9/x.json"}},
                    },
                }
            ],
        ),
    ],
)
def test_an_unusable_catalog_is_refused_before_the_turn(
    label: str, tools: list[dict[str, Any]]
) -> None:
    """A request whose tools cannot be used is refused without spending a
    ChatGPT turn: validating after the browser ran costs time and quota for a
    request that could never have worked."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(lambda: _call({**REQUEST, "tools": tools}, turn=turn))

    assert response.status_code == 400, label
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert seen == [], "the browser turn never ran"


def test_a_description_mentioning_a_ref_is_not_a_reference() -> None:
    """The `$ref` check walks schema KEYS: prose that merely mentions one is
    not a reference."""
    tools = [
        {
            "name": "Read",
            "description": 'reads a file; the schema uses "$ref" elsewhere',
            "input_schema": {"type": "object"},
        }
    ]
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(lambda: _call({**REQUEST, "tools": tools}, turn=turn))

    assert response.status_code == 200
    assert seen, "the turn ran"
    # The word survives into the prompt; only a schema KEY would be a reference.
    assert "uses" in seen[0] and "$ref" in seen[0]


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_non_json_constant_in_the_body_is_a_bad_request(constant: str) -> None:
    """`NaN` and `Infinity` are not JSON. Accepting one would let it reach a
    tool argument and then a reply a strict client cannot parse."""
    body = (
        f'{{"model": "{MODEL_ID}", "messages": [{{"role": "user", "content": "x"}}], '
        f'"temperature": {constant}}}'
    ).encode()

    async def call() -> httpx.Response:
        transport = _transport(create_app(_turn("the answer")))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.post(
                "/v1/messages", content=body, headers={"content-type": "application/json"}
            )

    response = _run(call)

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_the_prompt_carries_the_full_schema_the_calls_are_checked_against() -> None:
    """The model must SEE the constraints it will be judged by.

    A previous version showed `input_schema: {}` in the prompt while validating
    against the real schema — the model could not know the required fields, so
    it produced calls the endpoint then refused. Checking the tool NAME is not
    enough: this asserts `required` and `properties` reach the prompt.
    """
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "depth": {"type": "integer", "enum": [1, 2, 3]},
        },
        "required": ["path"],
    }
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(
        lambda: _call(
            {
                **REQUEST,
                "tools": [{"name": "Read", "description": "Read a file.", "input_schema": schema}],
            },
            turn=turn,
        )
    )

    assert response.status_code == 200
    prompt = seen[0]
    # The whole schema, not its name.
    assert '"required"' in prompt
    assert '"path"' in prompt
    assert '"depth"' in prompt
    assert '"enum"' in prompt
    # And it is the schema itself, not an empty object.
    assert '"input_schema": {}' not in prompt


# -- a failed tool reads as a failure ---------------------------------------


def test_a_failed_tool_result_is_labelled_as_an_error() -> None:
    """`is_error` is accepted, so it must mean something: a model that cannot
    tell "printed nothing" from "was refused" takes the wrong next step."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(
        lambda: _call(
            {
                "model": MODEL_ID,
                "messages": [
                    {"role": "user", "content": "run it"},
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "call_1",
                                "name": "Bash",
                                "input": {"command": "cat /root/x"},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "call_1",
                                "content": "Permission denied",
                                "is_error": True,
                            }
                        ],
                    },
                ],
            },
            turn=turn,
        )
    )

    assert response.status_code == 200
    prompt = seen[0]
    assert "[tool error for id=call_1]" in prompt
    assert "[tool result for id=call_1]" not in prompt


def test_a_successful_tool_result_keeps_the_plain_label() -> None:
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    _run(
        lambda: _call(
            {
                "model": MODEL_ID,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {
                                "type": "tool_use",
                                "id": "call_1",
                                "name": "Read",
                                "input": {},
                            }
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "call_1",
                                "content": "hello",
                                "is_error": False,
                            }
                        ],
                    },
                ],
            },
            turn=turn,
        )
    )

    assert "[tool result for id=call_1]" in seen[0]
    assert "[tool error" not in seen[0]


# -- a block belongs to a role ----------------------------------------------


@pytest.mark.parametrize(
    ("label", "message"),
    [
        (
            "tool_use in a user message",
            {
                "role": "user",
                "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
            },
        ),
        (
            "tool_result in an assistant message",
            {
                "role": "assistant",
                "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "x"}],
            },
        ),
    ],
)
def test_a_block_from_the_other_role_is_a_bad_request(label: str, message: dict[str, Any]) -> None:
    """A `tool_use` is the assistant acting; a `tool_result` is the user
    reporting back. Each block is valid on its own — the PAIR is what a
    transcript means, and the wrong pair would present the model's own call as
    the user's words."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(lambda: _call({**REQUEST, "messages": [message]}, turn=turn))

    assert response.status_code == 400, label
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert seen == [], "the browser turn never ran"


@pytest.mark.parametrize(
    ("label", "messages"),
    [
        (
            "a tool_use from the assistant",
            [
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "reading"},
                        {"type": "tool_use", "id": "call_1", "name": "Read", "input": {}},
                    ],
                }
            ],
        ),
        (
            "a tool_result from the user",
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "ok"}],
                },
            ],
        ),
    ],
)
def test_the_blocks_a_role_does_carry_are_accepted(
    label: str, messages: list[dict[str, Any]]
) -> None:
    response = _run(lambda: _call({**REQUEST, "messages": messages}))

    assert response.status_code == 200, label


def test_the_refusal_names_the_role_and_what_it_carries() -> None:
    """The caller has to be able to fix the request from the message alone."""
    message = {
        "role": "user",
        "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
    }

    response = _run(lambda: _call({**REQUEST, "messages": [message]}))

    text = response.json()["error"]["message"]
    assert "user" in text
    assert "ToolUseBlock" in text
    assert "ToolResultBlock" in text


# -- a block has to identify itself -----------------------------------------


@pytest.mark.parametrize(
    ("label", "message"),
    [
        (
            "a tool_use without an id",
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "", "name": "Read", "input": {}}],
            },
        ),
        (
            "a tool_use without a name",
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "call_1", "name": "", "input": {}}],
            },
        ),
        (
            "a tool_result without the call it answers",
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "", "content": "ok"}],
            },
        ),
    ],
)
def test_a_block_without_an_identity_is_a_bad_request(label: str, message: dict[str, Any]) -> None:
    """An empty id names nothing: the call cannot be told apart from any other,
    and a result that points at no call cannot be matched to one. Refused
    before the turn, so the browser is never touched for it."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(lambda: _call({**REQUEST, "messages": [message]}, turn=turn))

    assert response.status_code == 400, label
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert seen == [], "the browser turn never ran"


# -- the transcript has to fit itself ----------------------------------------


def test_a_tool_call_and_its_result_are_accepted() -> None:
    """The ordinary cycle: the assistant calls a tool, the user reports what it
    did, and the endpoint turns the whole exchange into the prompt."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(
        lambda: _call(
            {
                "model": MODEL_ID,
                "messages": [
                    {"role": "user", "content": "read the file"},
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "call_1", "content": "the file"}
                        ],
                    },
                ],
            },
            turn=turn,
        )
    )

    assert response.status_code == 200
    assert "id=call_1" in seen[0], "the call and its result are part of the transcript"


@pytest.mark.parametrize(
    ("label", "call_id", "messages"),
    [
        (
            "a result that answers no call",
            "nonexistent_call",
            [
                {"role": "user", "content": "Continue"},
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "nonexistent_call", "content": "ok"}
                    ],
                },
            ],
        ),
        (
            "a result that answers the same call twice",
            "call_1",
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "ok"}],
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "call_1", "content": "ok again"}
                    ],
                },
            ],
        ),
        (
            "a result that comes before the call it answers",
            "call_1",
            [
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1", "content": "ok"}],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
                },
            ],
        ),
        (
            "one call id used for two calls",
            "call_1",
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
                },
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
                },
            ],
        ),
    ],
)
def test_a_transcript_that_does_not_fit_itself_is_a_bad_request(
    label: str, call_id: str, messages: list[dict[str, Any]]
) -> None:
    """A result that answers nothing is not a transcript, it is a list of blocks
    that happens to be well-formed.

    The endpoint would turn it into plain text and hand it to the model, so the
    model would read an exchange that never happened — and the caller would
    find out only from the reply. Refused before the turn, so the browser is
    never touched for it.
    """
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(lambda: _call({**REQUEST, "messages": messages}, turn=turn))

    assert response.status_code == 400, label
    assert response.json()["error"]["type"] == "invalid_request_error", label
    assert seen == [], "the browser turn never ran"
    assert call_id in response.json()["error"]["message"], "the refusal names the id"


# -- a block carries the fields the API says it carries ----------------------


@pytest.mark.parametrize(
    ("label", "messages"),
    [
        (
            "a tool_use without its input",
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "Read"}],
                }
            ],
        ),
        (
            "a tool_result without its content",
            [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "call_1"}],
                },
            ],
        ),
    ],
)
def test_a_block_without_a_required_field_is_a_bad_request(
    label: str, messages: list[dict[str, Any]]
) -> None:
    """The API says these fields are required, and a missing one is not an
    empty one.

    `input` and `content` used to have defaults, so a call that named no
    arguments became a call with `{}` and a result that carried nothing became
    a result with an empty string. The model cannot tell that from a tool that
    really printed nothing — it is told the tool ran and said nothing, which
    is a different thing from "the caller never sent a result".
    """
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(lambda: _call({**REQUEST, "messages": messages}, turn=turn))

    assert response.status_code == 400, label
    assert response.json()["error"]["type"] == "invalid_request_error", label
    assert seen == [], "the browser turn never ran"


def test_an_explicitly_empty_input_and_content_are_accepted() -> None:
    """The empty values are values: a call with no arguments and a result with
    no output are both real, and both are said out loud."""
    seen: list[str] = []

    async def turn(prompt: str) -> str:
        seen.append(prompt)
        return "the answer"

    response = _run(
        lambda: _call(
            {
                "model": MODEL_ID,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "call_1", "name": "Read", "input": {}}
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "call_1", "content": ""}
                        ],
                    },
                ],
            },
            turn=turn,
        )
    )

    assert response.status_code == 200
    assert "[tool result for id=call_1]" in seen[0]
