"""The extraction of an answer, as properties (issue #57).

`extract_value` reads one JSON value out of a model's reply. The reply is
prose, so the rules that decide where a value starts are subtle — and the
unit tests can only offer the replies their author thought of.

These properties state what must hold for EVERY value:

* a reply that is one JSON value yields that value;
* the same value in a ```json fence yields that value;
* the same value in prose yields that value;
* a reply with no JSON in it is refused, not guessed at;
* a schema accepts the same value before and after the JSON round trip.
"""

from __future__ import annotations

import json

import pytest
from hypothesis import given
from hypothesis import strategies as st

from chatgpt_use.domain.structured import extract_value, load_schema

#: A JSON value, without the two things JSON cannot carry back: a float is
#: not exact in every language, and a backtick closes a code fence.
JSON_SCALAR = (
    st.none()
    | st.booleans()
    | st.integers(min_value=-(10**9), max_value=10**9)
    | st.text(max_size=40).filter(lambda text: "```" not in text)
)

#: A JSON value of any shape: a scalar, a list of them, a mapping of them.
JSON_VALUE = st.recursive(
    JSON_SCALAR,
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=20), children, max_size=4)
    ),
    max_leaves=12,
)

#: The structured values only: a scalar in prose is a question of context,
#: and a context is not what these properties are about.
JSON_STRUCTURE = st.recursive(
    JSON_VALUE,
    lambda children: (
        st.lists(children, min_size=1, max_size=4)
        | st.dictionaries(st.text(max_size=20), children, min_size=1, max_size=4)
    ),
    max_leaves=12,
)

#: The caller's schema: an object with a number and a name in it.
SCHEMA = {
    "type": "object",
    "properties": {"count": {"type": "integer"}, "name": {"type": "string"}},
    "required": ["count"],
    "additionalProperties": False,
}


@given(JSON_VALUE)
def test_a_reply_that_is_one_json_value_yields_that_value(value: object) -> None:
    """The whole reply is the answer."""
    assert extract_value(json.dumps(value)) == value


@given(JSON_VALUE)
def test_a_fenced_answer_is_extracted(value: object) -> None:
    """A ```json fence is the answer the model was asked for."""
    fenced = f"```json\n{json.dumps(value)}\n```"
    assert extract_value(fenced) == value


@given(JSON_STRUCTURE)
def test_an_answer_in_prose_is_extracted(value: object) -> None:
    """A structure in prose is the answer too."""
    assert extract_value(f"Here is the answer: {json.dumps(value)}") == value


@pytest.mark.parametrize(
    "reply",
    [
        "",
        "   ",
        "there is no JSON in this reply",
        "the answer is 3 credits left",
        "Result: not JSON",
    ],
)
def test_a_reply_without_json_is_refused(reply: str) -> None:
    """No value is invented out of prose."""
    with pytest.raises(ValueError):
        extract_value(reply)


#: A value the schema accepts: the required integer and the optional name.
#:
#: The round-trip property used to draw from every JSON value, and almost all
#: of them are rejected by this schema — so it compared two rejections and
#: would have passed a validator that rejects everything (review R12). The
#: values now come from both sides of the schema.
SCHEMA_VALUE = st.fixed_dictionaries(
    {
        "count": st.integers(min_value=-(10**9), max_value=10**9),
        "name": st.text(max_size=40),
    }
)

#: A value the schema rejects: the count is a string, not a number.
REJECTED_VALUE = st.fixed_dictionaries({"count": st.text(max_size=40)})


@given(SCHEMA_VALUE)
def test_a_schema_accepts_the_value_it_describes(value: object) -> None:
    """The schema accepts what it describes."""
    schema = load_schema(SCHEMA)
    assert schema.accepts(value)
    assert schema.accepts(json.loads(json.dumps(value)))


@given(st.one_of(SCHEMA_VALUE, REJECTED_VALUE))
def test_a_schema_accepts_the_same_value_after_the_json_round_trip(value: object) -> None:
    """The validator's answer does not depend on the encoding."""
    schema = load_schema(SCHEMA)
    assert schema.accepts(json.loads(json.dumps(value))) == schema.accepts(value)
