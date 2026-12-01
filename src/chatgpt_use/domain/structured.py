"""`--output-schema`: extract the one JSON value from a reply and judge it.

The rule this module exists to enforce: a turn that failed, stalled or
answered in the wrong shape must never read as an answer. `completed` means
the reply held one JSON value that validated; every other status says what
went wrong.

There are no repair turns. A reply that fails validation is reported with the
raw text: asking the model to fix its JSON would be another paid turn the
caller did not ask for, and issue #33 is explicit that schema violations stay
terminal.

The extraction and the validation are pure — a reply in, errors out — so the
whole thing is decided offline. Only reading the schema file is I/O, and that
lives in the use case.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

__all__ = [
    "Schema",
    "ValidationError",
    "extract_value",
    "instruction",
    "load_schema",
]


@dataclass(frozen=True, slots=True)
class ValidationError:
    """One schema violation: where it is, and what is wrong.

    `path` is JSON Pointer-ish (`/findings/0/line`), the same shape the Rust
    reference writes (`instance_path`), so a caller's tooling keeps working.
    """

    path: str
    message: str

    def to_json(self) -> dict[str, str]:
        return {"path": self.path, "message": self.message}


@dataclass(frozen=True, slots=True)
class Schema:
    """A caller's JSON Schema, compiled once."""

    source: Mapping[str, Any]
    _validator: Draft202012Validator

    def errors(self, value: Any) -> list[ValidationError]:
        """Every violation of `value`, in the validator's order."""
        return [
            ValidationError(path=_pointer(error.absolute_path), message=str(error.message))
            for error in self._validator.iter_errors(value)
        ]

    def accepts(self, value: Any) -> bool:
        return not self.errors(value)


def _pointer(parts: Any) -> str:
    """A JSON path as `/a/0/b`, escaping the two characters JSON Pointer does."""
    out = ""
    for part in parts:
        text = str(part).replace("~", "~0").replace("/", "~1")
        out += f"/{text}"
    return out


def load_schema(source: Any) -> Schema:
    """Compile a caller's schema, or raise `ValueError` saying why.

    A schema that references a remote document cannot compile here: nothing is
    fetched, so a caller's schema has to be self-contained. Saying so is
    better than leaving them with a resolver error.
    """
    if not isinstance(source, Mapping):
        raise ValueError("a JSON Schema must be a JSON object")
    remote = _remote_ref(source)
    if remote is not None:
        # Nothing is fetched, so this would only fail later — during the
        # answer, after a browser turn has been spent. Say so now.
        raise ValueError(
            f"the schema references {remote}, which is not fetched (schemas must be self-contained)"
        )
    # The constructor does not raise for every malformed schema; `check_schema`
    # is the explicit validation. Without it a bad schema compiles and fails
    # later, during the answer — after a browser turn has been spent.
    try:
        Draft202012Validator.check_schema(source)
        validator = Draft202012Validator(source)
    except SchemaError as exc:
        raise ValueError(_schema_problem(exc)) from None
    return Schema(source=dict(source), _validator=validator)


def _remote_ref(node: Any) -> str | None:
    """The first `$ref` that is not a fragment of this document, if any."""
    if isinstance(node, Mapping):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref and not ref.startswith("#"):
            return ref
        for value in node.values():
            found = _remote_ref(value)
            if found is not None:
                return found
        return None
    if isinstance(node, list):
        for item in node:
            found = _remote_ref(item)
            if found is not None:
                return found
    return None


def _schema_problem(exc: SchemaError) -> str:
    """What is wrong with a schema, in terms a caller can act on."""
    message = str(exc)
    if "$ref" in message or "etriev" in message or "esolv" in message:
        return f"{message} (schemas must be self-contained: external $ref is not fetched)"
    return message


def instruction(schema: Schema) -> str:
    """What the model is told to answer in, exactly as the Rust reference says it.

    It is a `required` segment of the message, not a post-processing step: a
    model that never saw the schema cannot be expected to answer in its shape.
    """
    pretty = json.dumps(dict(schema.source), indent=2, ensure_ascii=False)
    return (
        "\n\n---\nAnswer with exactly one JSON value that validates against the JSON "
        "Schema below. Output only that JSON, with no explanation before or after it.\n\n"
        f"```json\n{pretty}\n```"
    )


def extract_value(reply: str) -> Any:
    """The one JSON value in `reply`, or `ValueError` saying why there is none.

    The whole reply if it parses; else a fenced ```json block; else the first
    balanced object in the prose. A truncated reply yields what is there and
    fails to parse, which is the honest answer.
    """
    text = reply.strip()
    if not text:
        raise ValueError("the reply was empty")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    candidate = _json_object(text)
    if candidate is None:
        raise ValueError("no JSON value found in the reply")
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"the JSON in the reply does not parse: {exc}") from None


def _json_object(text: str) -> str | None:
    """The first balanced `{...}` span that parses as an object, else the first.

    Not simply the first brace: the conversation record wraps code as
    `<CodeBlock editable={false}>`, and that attribute is a balanced pair
    ahead of the real object. Only sibling spans are candidates, never one
    nested inside a malformed span — so a broken reply cannot yield a partial
    value by accident.
    """
    fenced = _fenced_json(text)
    if fenced is not None:
        return fenced
    first: str | None = None
    at = 0
    while (start := text.find("{", at)) != -1:
        span = _balanced(text, start)
        if span is None:
            return first
        if _parses_as_object(span):
            return span
        if first is None:
            first = span
        at = start + len(span)
    return first


def _fenced_json(text: str) -> str | None:
    """The body of a ```json fence, if the reply has one."""
    lowered = text.lower()
    opened = lowered.find("```json")
    if opened == -1:
        return None
    body_start = text.find("\n", opened)
    if body_start == -1:
        return None
    closed = text.find("```", body_start)
    body = text[body_start + 1 : closed if closed != -1 else len(text)].strip()
    return body or None


def _balanced(text: str, start: int) -> str | None:
    """The `{...}` span at `start`, honouring strings and escapes."""
    depth = 0
    index = start
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
        index += 1
    return None


def _parses_as_object(span: str) -> bool:
    try:
        return isinstance(json.loads(span), dict)
    except json.JSONDecodeError:
        return False
