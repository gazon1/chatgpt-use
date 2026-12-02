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
    CatalogError,
    Reply,
    ToolCall,
    catalog,
    parse_reply,
    system_prompt,
    validate_calls,
)


def _tools(*tools: Any) -> dict[str, Any]:
    """The compiled catalog of a request — what `parse_reply` now takes."""
    return catalog(list(tools))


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
    reply = parse_reply("The answer is 42.", tools=_tools(*TOOLS))

    assert reply == Reply(text="The answer is 42.")
    assert not reply.is_tool_use


def test_a_valid_envelope_becomes_calls() -> None:
    reply = parse_reply(
        _envelope({"id": "call_1", "name": "Read", "input": {"file_path": "/w/a.txt"}}),
        tools=_tools(*TOOLS),
    )

    assert reply.calls == (ToolCall(id="call_1", name="Read", input={"file_path": "/w/a.txt"}),)
    assert reply.is_tool_use


def test_a_missing_id_gets_a_positional_one() -> None:
    """Models drop the id for a single call; the client still needs one to
    correlate the result."""
    reply = parse_reply(_envelope({"name": "Read", "input": {}}), tools=_tools(*TOOLS))

    assert [call.id for call in reply.calls] == ["call_0"]


@pytest.mark.parametrize("key", ["input", "arguments", "parameters", "args"])
def test_the_argument_bag_is_read_under_any_of_its_names(key: str) -> None:
    reply = parse_reply(_envelope({"name": "Read", key: {"a": 1}}), tools=_tools(*TOOLS))

    assert reply.calls[0].input == {"a": 1}


def test_a_no_argument_tool_may_omit_the_bag() -> None:
    reply = parse_reply(_envelope({"name": "Read"}), tools=_tools(*TOOLS))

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
    reply = parse_reply(_envelope(envelope), tools=_tools(*TOOLS))

    assert not reply.is_tool_use, label
    assert reply.text, "nothing is dropped: the caller still gets the model's words"


def test_duplicate_ids_are_rejected() -> None:
    """Two calls with one id cannot be told apart by their results."""
    reply = parse_reply(
        _envelope(
            {"id": "call_1", "name": "Read", "input": {}},
            {"id": "call_1", "name": "Bash", "input": {}},
        ),
        tools=_tools(*TOOLS),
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
        tools=_tools(*TOOLS),
    )

    assert not reply.is_tool_use


def test_an_empty_envelope_is_a_plain_answer() -> None:
    reply = parse_reply('{"tool_calls": []}', tools=_tools(*TOOLS))

    assert not reply.is_tool_use


def test_no_catalog_means_no_name_check_but_the_shape_still_holds() -> None:
    """Without an advertised catalog there is nothing to check a name against;
    the structural rules still apply."""
    assert parse_reply(_envelope({"name": "Anything", "input": {}})).is_tool_use
    assert not parse_reply(_envelope({"name": "Anything", "input": "x"})).is_tool_use


# -- the envelope in prose ---------------------------------------------------


def test_a_fence_that_is_the_whole_reply_is_a_call() -> None:
    """A lone fenced envelope — what the protocol asks for — is a call."""
    text = (
        "```json\n"
        '{"tool_calls": [{"id": "call_1", "name": "Read", "input": {"file_path": "a"}}]}\n'
        "```"
    )

    assert parse_reply(text, tools=_tools(*TOOLS)).is_tool_use


@pytest.mark.parametrize(
    ("label", "text"),
    [
        (
            "prose before and after",
            "I'll read it.\n\n```json\n"
            '{"tool_calls": [{"id": "call_1", "name": "Read", "input": {}}]}\n'
            "```\n\nThat should be enough.",
        ),
        (
            "a quoted example",
            'The format is {"tool_calls": [{"name": "Read", "input": {}}]} — use it.',
        ),
        (
            "two objects",
            '{"note": 1}\n{"tool_calls": [{"name": "Read", "input": {}}]}',
        ),
        (
            "trailing question",
            '{"tool_calls": [{"name": "Read", "input": {}}]}\nShall I go ahead?',
        ),
    ],
)
def test_an_envelope_surrounded_by_anything_stays_text(label: str, text: str) -> None:
    """The review's finding #1: a reply that DISCUSSES the protocol must not be
    executed as one. Only a reply that is the envelope, whole, is a call."""
    reply = parse_reply(text, tools=_tools(*TOOLS))

    assert not reply.is_tool_use, label
    assert reply.text == text, "the caller still sees what the model wrote"


@pytest.mark.parametrize(
    ("label", "arguments", "expected"),
    [
        ("a brace", {"command": 'echo "{"'}, {"command": 'echo "{"'}),
        ("escaped quotes", {"command": 'echo "hi"'}, {"command": 'echo "hi"'}),
        ("a nested object", {"o": {"a": 1}}, {"o": {"a": 1}}),
        ("an array", {"xs": [1, 2]}, {"xs": [1, 2]}),
        ("a closing brace in a string", {"re": "}"}, {"re": "}"}),
    ],
)
def test_json_shape_inside_an_argument_is_parsed_by_json_itself(
    label: str, arguments: dict[str, Any], expected: dict[str, Any]
) -> None:
    """The envelope is parsed with `json.JSONDecoder.raw_decode`, so nesting,
    quotes and escapes inside an argument are not special cases this code can
    get wrong — a hand-rolled brace counter could."""
    import json

    text = json.dumps({"tool_calls": [{"name": "Bash", "input": arguments}]})

    reply = parse_reply(text, tools=_tools(*TOOLS))

    assert reply.is_tool_use, label
    assert reply.calls[0].input == expected, label


def test_an_example_of_the_protocol_in_prose_is_not_a_call_when_it_is_not_one() -> None:
    """Prose that merely mentions `tool_calls` is text: the object has to parse
    and carry a non-empty, valid list."""
    assert not parse_reply('The field is called "tool_calls" in the envelope.').is_tool_use
    assert not parse_reply('{"tool_calls": "not a list"}').is_tool_use


def test_a_broken_object_is_text() -> None:
    assert not parse_reply('{"tool_calls": [{').is_tool_use


def test_validate_calls_is_the_single_decision_point() -> None:
    """`parse_reply` delegates every judgement here, so the rules have one home."""
    assert validate_calls([{"name": "Read", "input": {}}], tools=_tools(*TOOLS)) == (
        ToolCall(id="call_0", name="Read", input={}),
    )
    assert validate_calls([{"name": "Nope", "input": {}}], tools=_tools(*TOOLS)) is None


# -- the prompt side still says what it must --------------------------------


def test_the_prompt_carries_the_catalog_and_the_rules() -> None:
    """`system_prompt` takes the compiled catalog, and shows each tool's real
    schema — reading it from `Advertised.schema`, never an empty object."""
    prompt = system_prompt(list(_tools(*SCHEMA_TOOLS).values()), "read the file")

    assert '"name": "Read"' in prompt
    assert "read the file" in prompt
    assert "tool_calls" in prompt
    # The schema itself, not a placeholder.
    assert '"required"' in prompt
    assert '"file_path"' in prompt
    assert '"input_schema": {}' not in prompt


# -- the arguments are checked against the advertised schema -----------------


SCHEMA_TOOLS: list[dict[str, Any]] = [
    {
        "name": "Read",
        "input_schema": {
            "type": "object",
            "required": ["file_path"],
            "properties": {"file_path": {"type": "string"}},
        },
    }
]


def _one(name: str, arguments: Any) -> str:
    import json

    return json.dumps({"tool_calls": [{"id": "c", "name": name, "input": arguments}]})


def test_arguments_that_fit_the_schema_are_accepted() -> None:
    reply = parse_reply(_one("Read", {"file_path": "a.txt"}), tools=_tools(*SCHEMA_TOOLS))

    assert reply.calls[0].input == {"file_path": "a.txt"}


@pytest.mark.parametrize(
    ("label", "arguments"),
    [
        ("wrong type", {"file_path": 123}),
        ("required missing", {}),
    ],
)
def test_arguments_that_break_the_schema_keep_the_reply_as_text(
    label: str, arguments: dict[str, Any]
) -> None:
    """The client's own tool would reject this call; the boundary is where that
    has to be caught, not inside the tool."""
    assert not parse_reply(_one("Read", arguments), tools=_tools(*SCHEMA_TOOLS)).is_tool_use, label


def test_an_extra_property_is_allowed_unless_the_schema_forbids_it() -> None:
    """JSON Schema allows extra properties by default; the check follows the
    caller's schema rather than inventing a stricter rule."""
    assert parse_reply(
        _one("Read", {"file_path": "a", "extra": 1}), tools=_tools(*SCHEMA_TOOLS)
    ).is_tool_use

    closed = [
        {
            "name": "Read",
            "input_schema": {
                "type": "object",
                "required": ["file_path"],
                "properties": {"file_path": {"type": "string"}},
                "additionalProperties": False,
            },
        }
    ]
    assert not parse_reply(
        _one("Read", {"file_path": "a", "extra": 1}), tools=_tools(*closed)
    ).is_tool_use


def test_a_tool_whose_schema_cannot_be_compiled_refuses_the_request() -> None:
    """A schema the endpoint cannot use is refused at the boundary — before a
    ChatGPT turn is spent on a request whose tools could never be validated."""
    with pytest.raises(CatalogError):
        _tools({"name": "Anything", "input_schema": {"type": "not-a-type"}})


def test_a_schema_less_tool_is_refused_by_the_request_model() -> None:
    """`input_schema` is required: without it neither the prompt nor the
    argument check can be built."""
    from pydantic import ValidationError

    from chatgpt_use.adapters.http.anthropic import Tool

    with pytest.raises(ValidationError):
        Tool.model_validate({"name": "Anything"})


def test_an_unusable_schema_never_accepts_the_call() -> None:
    """A schema that cannot be applied proves nothing about the arguments, so
    the call is not shown to fit it."""
    with pytest.raises(CatalogError):
        _tools({"name": "Read", "input_schema": {"type": "not-a-type"}})


# -- the catalog is compiled once, at the request boundary -------------------


def test_the_validator_is_compiled_once_per_request_not_per_call() -> None:
    """`jsonschema.validate` re-checks the schema on every call; the catalog
    holds validators built once, so a turn with several calls checks the
    arguments without re-compiling anything."""
    tools = _tools(*SCHEMA_TOOLS)

    assert list(tools) == ["Read"]
    validator = tools["Read"].validator
    assert validator is not None
    # Same object for every call, and it answers without touching schemas again.
    assert tools["Read"].validator is validator
    assert tools["Read"].accepts({"file_path": "a"})
    assert not tools["Read"].accepts({"file_path": 1})


def test_a_remote_ref_is_never_resolved() -> None:
    """A client-supplied `$ref` would make the library fetch a URL. That turns
    a request body into an outbound request, so such a schema is refused —
    before it can be used, and without raising at validation time."""
    with pytest.raises(CatalogError):
        _tools(
            {
                "name": "Read",
                "input_schema": {
                    "type": "object",
                    "properties": {"a": {"$ref": "http://127.0.0.1:9/x.json"}},
                },
            }
        )


def test_an_absurdly_deep_schema_is_refused() -> None:
    """Schemas are untrusted input; an absurd one is only a way to spend the
    endpoint's time."""
    deep: Any = {"type": "object"}
    for _ in range(80):
        deep = {"type": "object", "properties": {"a": deep}}

    with pytest.raises(CatalogError):
        _tools({"name": "Read", "input_schema": deep})


def test_duplicated_tool_names_refuse_the_request() -> None:
    """The prompt would advertise two tools that validate as one, so the model
    could be shown a schema its call is checked against the other one."""
    with pytest.raises(CatalogError):
        _tools(
            {"name": "Read", "input_schema": {"type": "object"}},
            {"name": "Read", "input_schema": {"type": "object"}},
        )


def test_a_nameless_tool_refuses_the_request() -> None:
    with pytest.raises(CatalogError):
        _tools({"name": "", "input_schema": {"type": "object"}})


# -- strict JSON, and references that are not references ---------------------


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_a_non_json_constant_in_the_reply_keeps_it_text(constant: str) -> None:
    """The reply parser is as strict as the request parser: a constant JSON does
    not have cannot reach a tool argument."""
    reply = f'{{"tool_calls":[{{"name":"Read","input":{{"x": {constant}}}}}]}}'

    assert not parse_reply(reply, tools=_tools(*TOOLS)).is_tool_use


def test_a_ref_inside_data_is_not_a_reference() -> None:
    """`examples`, `default`, `const` and `enum` hold arbitrary JSON. A `$ref`
    key there is a value the caller wrote, not an instruction to a resolver."""
    schema = {
        "type": "object",
        "examples": [{"$ref": "just an example"}],
        "default": {"$ref": "also data"},
        "properties": {"a": {"type": "string"}},
    }

    tools = _tools({"name": "Read", "input_schema": schema})

    assert tools["Read"].validator is not None


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"a": {"$ref": "http://x/y.json"}}},
        {"type": "object", "allOf": [{"$ref": "http://x/y.json"}]},
        {"type": "object", "items": {"$dynamicRef": "#meta"}},
        {"$ref": "#/definitions/a"},
    ],
)
def test_a_ref_in_a_schema_position_is_refused(schema: dict[str, Any]) -> None:
    """A real reference could be resolved over the network, which turns a
    request body into an outbound request."""
    with pytest.raises(CatalogError):
        _tools({"name": "Read", "input_schema": schema})
