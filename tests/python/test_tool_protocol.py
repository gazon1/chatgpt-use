"""The text tool-call protocol: the prompt side, and the reply side.

The reply side is what makes the served endpoint real (issue #19): the channel
returns TEXT, and an Anthropic client only acts on a validated `tool_use`
block. A half-validated call is worse than no call — the client would run
something the model never meant — so the envelope is all-or-nothing.
"""

from __future__ import annotations

from typing import Any

import pytest

from chatgpt_use.adapters.http.tool_protocol import (
    Reply,
    ToolCall,
    parse_reply,
    system_prompt,
    validate_calls,
)

#: The catalog a request advertises.
TOOLS: list[dict[str, Any]] = [
    {"name": "Read", "description": "Read a file.", "input_schema": {"type": "object"}},
    {"name": "Bash", "description": "Run a command.", "input_schema": {"type": "object"}},
]


def _envelope(*calls: Any) -> str:
    """A reply carrying one envelope, as the page renders it."""
    import json

    return "JSON\n" + json.dumps({"tool_calls": list(calls)})


def test_a_plain_answer_is_text_and_has_no_calls() -> None:
    reply = parse_reply("The answer is 42.", tools=TOOLS)

    assert reply == Reply(text="The answer is 42.")
    assert not reply.is_tool_use


def test_a_valid_envelope_becomes_calls() -> None:
    reply = parse_reply(
        _envelope({"id": "call_1", "name": "Read", "input": {"file_path": "/w/a.txt"}}),
        tools=TOOLS,
    )

    assert reply.calls == (ToolCall(id="call_1", name="Read", input={"file_path": "/w/a.txt"}),)
    assert reply.is_tool_use


def test_a_missing_id_gets_a_positional_one() -> None:
    """Models drop the id for a single call; the client still needs one to
    correlate the result."""
    reply = parse_reply(_envelope({"name": "Read", "input": {}}), tools=TOOLS)

    assert [call.id for call in reply.calls] == ["call_0"]


@pytest.mark.parametrize("key", ["input", "arguments", "parameters", "args"])
def test_the_argument_bag_is_read_under_any_of_its_names(key: str) -> None:
    reply = parse_reply(_envelope({"name": "Read", key: {"a": 1}}), tools=TOOLS)

    assert reply.calls[0].input == {"a": 1}


def test_a_no_argument_tool_may_omit_the_bag() -> None:
    reply = parse_reply(_envelope({"name": "Read"}), tools=TOOLS)

    assert reply.calls[0].input == {}


# -- what must never become a call -------------------------------------------


@pytest.mark.parametrize(
    ("label", "envelope"),
    [
        ("no name", {"id": "call_1", "input": {}}),
        ("empty name", {"id": "call_1", "name": "", "input": {}}),
        ("name is not a string", {"id": "call_1", "name": 7, "input": {}}),
        ("unknown tool", {"id": "call_1", "name": "rm_rf", "input": {}}),
        ("id is not a string", {"id": 123, "name": "Read", "input": {}}),
        ("id is empty", {"id": "", "name": "Read", "input": {}}),
        ("input is a string", {"id": "call_1", "name": "Read", "input": "not an object"}),
        ("input is a list", {"id": "call_1", "name": "Read", "input": [1, 2]}),
        ("input is a number", {"id": "call_1", "name": "Read", "input": 3}),
    ],
)
def test_a_malformed_call_keeps_the_whole_reply_as_text(
    label: str, envelope: dict[str, Any]
) -> None:
    reply = parse_reply(_envelope(envelope), tools=TOOLS)

    assert not reply.is_tool_use, label
    assert reply.text, "nothing is dropped: the caller still gets the model's words"


def test_duplicate_ids_are_rejected() -> None:
    """Two calls with one id cannot be told apart by their results."""
    reply = parse_reply(
        _envelope(
            {"id": "call_1", "name": "Read", "input": {}},
            {"id": "call_1", "name": "Bash", "input": {}},
        ),
        tools=TOOLS,
    )

    assert not reply.is_tool_use


def test_one_bad_call_rejects_the_batch() -> None:
    """All or nothing: running the good half and dropping the rest silently is
    the failure mode this prevents."""
    reply = parse_reply(
        _envelope(
            {"id": "call_1", "name": "Read", "input": {}},
            {"id": "call_2", "name": "Unknown", "input": {}},
        ),
        tools=TOOLS,
    )

    assert not reply.is_tool_use


def test_an_empty_envelope_is_a_plain_answer() -> None:
    reply = parse_reply('{"tool_calls": []}', tools=TOOLS)

    assert not reply.is_tool_use


def test_no_catalog_means_no_name_check_but_the_shape_still_holds() -> None:
    """Without an advertised catalog there is nothing to check a name against;
    the structural rules still apply."""
    assert parse_reply(_envelope({"name": "Anything", "input": {}})).is_tool_use
    assert not parse_reply(_envelope({"name": "Anything", "input": "x"})).is_tool_use


# -- the envelope in prose ---------------------------------------------------


def test_an_envelope_inside_a_fenced_block_and_prose_is_found() -> None:
    text = (
        "I'll read it.\n\n"
        "```json\n"
        '{"tool_calls": [{"id": "call_1", "name": "Read", "input": {"file_path": "a"}}]}\n'
        "```\n\nThat should be enough."
    )

    assert parse_reply(text, tools=TOOLS).is_tool_use


def test_a_brace_inside_an_argument_does_not_break_the_scan() -> None:
    """A tool argument holding `{` — a regex, a template, a code snippet — would
    unbalance naive brace counting."""
    text = '{"tool_calls": [{"name": "Bash", "input": {"command": "echo \\"{\\" ; }"}}]}'

    reply = parse_reply(text, tools=TOOLS)

    assert reply.is_tool_use
    assert reply.calls[0].input == {"command": 'echo "{" ; }'}


def test_an_example_of_the_protocol_in_prose_is_not_a_call_when_it_is_not_one() -> None:
    """Prose that merely mentions `tool_calls` is text: the object has to parse
    and carry a non-empty, valid list."""
    assert not parse_reply('The field is called "tool_calls" in the envelope.').is_tool_use
    assert not parse_reply('{"tool_calls": "not a list"}').is_tool_use


def test_a_broken_object_is_text() -> None:
    assert not parse_reply('{"tool_calls": [{').is_tool_use


def test_validate_calls_is_the_single_decision_point() -> None:
    """`parse_reply` delegates every judgement here, so the rules have one home."""
    assert validate_calls([{"name": "Read", "input": {}}], tools=TOOLS) == (
        ToolCall(id="call_0", name="Read", input={}),
    )
    assert validate_calls([{"name": "Nope", "input": {}}], tools=TOOLS) is None


# -- the prompt side still says what it must --------------------------------


def test_the_prompt_carries_the_catalog_and_the_rules() -> None:
    prompt = system_prompt(TOOLS, "read the file")

    assert '"name": "Read"' in prompt
    assert "read the file" in prompt
    assert "tool_calls" in prompt
