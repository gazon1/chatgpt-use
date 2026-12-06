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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from jsonschema.protocols import Validator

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
    _validator: Validator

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

    A caller's schema may describe ANY JSON value, so the extraction is not
    limited to objects: an array, a string, a number, a boolean and `null` are
    all values a schema can accept, and refusing them here would make
    `Draft202012Validator` promise more than this module delivers (PR #48
    review, round seven).

    Order: the whole reply, then a fenced ```json block, then the first
    balanced value in the prose. A truncated reply yields what is there and
    fails to parse, which is the honest answer.
    """
    text = reply.strip()
    if not text:
        raise ValueError("the reply was empty")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    fenced = _fenced_json(text)
    if fenced is not None:
        try:
            return json.loads(fenced)
        except json.JSONDecodeError:
            pass  # fall through to the prose scan
    candidate = _first_value(text)
    if candidate is None:
        raise ValueError("no JSON value found in the reply")
    try:
        return json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise ValueError(f"the JSON in the reply does not parse: {exc}") from None


def _first_value(text: str) -> str | None:
    """The first balanced JSON value in `text`, of any type.

    Objects and arrays are found by bracket balance, in the order they appear
    in the reply: the first value offered is the answer, whatever its type.
    A scalar is only taken when it parses on its own at that position, so
    "3 credits left" does not become the number 3; and a bracketed span that
    parses wins over a scalar earlier in the prose, because it is the more
    deliberate answer.
    """
    if "{" in text or "[" in text:
        # The reply opened a structure. Either it balanced and parses — in
        # which case that is the answer — or it did not, and picking a number
        # out of the wreckage would invent a value nobody offered.
        return _first_structure(text)
    return _scalar(text)


#: The one JSON parser: the standard decoder does the reading, this module
#: only decides WHERE a value starts.
_DECODER = json.JSONDecoder()


def _first_structure(text: str) -> str | None:
    """The first balanced `{...}` or `[...]` in `text`, in source order.

    A structure that never closes ends the scan — unless it never was a
    structure: a brace in prose that only looks like JSON (`{"key": some
    words`) opens nothing, so the scan goes on to the next candidate
    (PR #48 review, round three, finding 5, and round eleven, finding 2).

    A candidate that IS a JSON document that lost its end still ends the
    scan: everything after it is inside it, and a value nested in a damaged
    structure is a fragment of it, not an answer.

    shortcut: prose that opens a JSON-looking structure with a real JSON
    value in it (`{"key": 1` in a sentence) still hides the JSON below it.
    The two shapes cannot be told apart without guessing, and guessing here
    would bring the nested-fragment bug back.
    """
    at = 0
    while True:
        start = _next_opener(text, at)
        if start < 0:
            return None
        if not _looks_like_json(text, start):
            at = start + 1  # a brace in prose: it opens nothing
            continue
        end = _balanced_end(text, start)
        if end < 0:
            if _damaged_json(text, start):
                return None  # a damaged document: no fragment is taken out of it
            at = start + 1  # prose that only looks like JSON: keep looking
            continue
        span = text[start:end]
        try:
            _DECODER.decode(span)
        except json.JSONDecodeError:
            at = end  # not JSON after all (`{false}` in a code block); keep looking
            continue
        return span


def _damaged_json(text: str, start: int) -> bool:
    """Is the fragment at `start` a JSON document that lost its end?

    A member with a real JSON value (`"key": 1`, `"key": {"a": 2}`) means the
    text was JSON and was cut: everything after it is inside that document.
    Prose that merely looks like JSON (`{"key": some words`) has no such
    member, and the answer below it is still the answer.
    """
    key = text.find('"', start)
    if key < 0:
        return False
    colon = text.find(":", key)
    if colon < 0:
        return False
    value = text[colon + 1 :].lstrip()
    if not value:
        return False
    try:
        _DECODER.raw_decode(value)
    except json.JSONDecodeError:
        return False
    return True


def _looks_like_json(text: str, start: int) -> bool:
    """Is the opener at `start` the start of a JSON value, or prose?

    JSON continues an object with a key or an empty pair, and an array with a
    value — so the character after the opener decides. A brace that is followed
    by a word opens nothing.
    """
    rest = text[start + 1 :].lstrip()
    if not rest:
        return False
    first = rest[0]
    if text[start] == "{":
        return first in ('"', "}")
    return first in ('"', "{", "[", "]", "-", "t", "f", "n") or first.isdigit()


def _next_opener(text: str, at: int) -> int:
    """The index of the next `{` or `[` at or after `at`, or -1."""
    index = text.find("{", at)
    bracket = text.find("[", at)
    if index < 0:
        return bracket
    if bracket < 0:
        return index
    return min(index, bracket)


def _balanced_end(text: str, start: int) -> int:
    """The index just past the closer that ends the structure at `start`.

    -1 when the structure never closes, or when a closer does not match the
    opener it belongs to. Strings are honoured, so a brace inside a string is
    not a structure.
    """
    stack: list[str] = []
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
        elif char in "{[":
            stack.append("}" if char == "{" else "]")
        elif char in "}]":
            if not stack or stack[-1] != char:
                return -1  # a closer that does not match: the structure is damaged
            stack.pop()
            if not stack:
                return index + 1
        index += 1
    return -1


def _scalar(text: str) -> str | None:
    """The first parseable JSON scalar in `text`, if there is one.

    A string is looked for before an unquoted scalar: `"42"` is the string
    "42", not the number 42, and a schema that says `type: string` has to see
    the string (PR #48 review, finding 4).

    A number or literal embedded in a sentence is prose, not an answer, so a
    candidate sitting inside words is skipped: only a scalar that stands on
    its own — after a colon, on its own line, after punctuation — counts.

    A quoted region is prose when the string in it was refused, so the
    number inside it is prose too: `The count is "42".` offers no value at
    all (PR #48 review, round twelve, finding 1).
    """
    quoted = _first_string(text)
    if quoted is not None:
        return quoted
    return _first_number(text, _quoted_spans(text))


def _first_string(text: str) -> str | None:
    """The JSON string in `text` that its surroundings offer as the answer.

    A quote in a sentence is prose: `The word "status" appears above` names
    a word, it does not answer, and a schema that says `type: string` must
    not be satisfied by it (PR #48 review, round eleven, finding 1).

    A string is an answer when it stands on its own, when a marker
    introduces it (`Answer:`, `Result:`) or when a label introduces it
    (`name: "x"`). Ending the reply is not a reason on its own: `The word
    "status".` ends with a quote and answers nothing (PR #48 review, round
    twelve, finding 1). Of several candidates the strongest context wins,
    and among equals the later one: the answer is usually the last thing
    the reply says.

    The string is read with the standard decoder, so an escaped quote or a
    doubled backslash ends the string where it really ends — not where the
    next quote happens to be.
    """
    best: tuple[int, str] | None = None
    at = text.find('"')
    while at >= 0:
        try:
            value, end = _DECODER.raw_decode(text, at)
        except json.JSONDecodeError:
            at = text.find('"', at + 1)
            continue
        if isinstance(value, str):
            score = _string_score(text, at, end)
            if best is None or score >= best[0]:
                best = (score, text[at:end])
        at = text.find('"', at + 1)
    if best is None or best[0] <= 0:
        return None
    return best[1]


#: The words that introduce an answer, and so outrank a plain label.
_MARKERS = ("answer:", "result:", "output:", "json:")


def _string_score(text: str, start: int, end: int) -> int:
    """How strongly the surroundings say that this string is the answer.

    4 — a marker introduces it (`Result: "ok"`);
    3 — it stands alone on its line;
    2 — a label introduces it (`name: "ok"`);
    0 — it is quoted inside a sentence, which is prose.

    The end of the reply is not a context of its own: a quote that ends a
    sentence (`The word "status".`) is prose, and the sentence it ends says
    nothing about the answer (PR #48 review, round twelve, finding 1).
    """
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end < 0:
        line_end = len(text)
    before = text[line_start:start]
    after = text[end:line_end]
    if after.lstrip()[:1].isalpha():
        return 0  # a word follows the quote: it is quoted inside a sentence
    if not before.strip() and not after.strip(" \t\r\n.,;:!?"):
        return 3  # the quote stands alone on its line
    return _introduced(before)


def _introduced(before: str) -> int:
    """Does a marker or a label introduce the value? How strongly?"""
    stripped = before.rstrip()
    if not stripped:
        return 0
    lowered = stripped.lower()
    if any(lowered.endswith(marker) for marker in _MARKERS):
        return 4
    if stripped.endswith(":"):
        return 2
    return 0


def _first_number(text: str, spans: Sequence[tuple[int, int]] = ()) -> str | None:
    """The first number or literal in `text` that stands on its own.

    A number inside a quoted string is part of that quote, and a quote that
    was refused as an answer is prose: `The count is "42".` offers no
    number (PR #48 review, round twelve, finding 1).
    """
    for index, char in enumerate(text):
        if char not in "-0123456789tfn":
            continue
        if any(start < index < end for start, end in spans):
            continue
        try:
            _value, end = _DECODER.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        if _inside_prose(text, index, end):
            continue
        return text[index:end]
    return None


def _quoted_spans(text: str) -> list[tuple[int, int]]:
    """The spans of the quoted strings in `text`, in source order."""
    spans: list[tuple[int, int]] = []
    at = text.find('"')
    while at >= 0:
        try:
            value, end = _DECODER.raw_decode(text, at)
        except json.JSONDecodeError:
            at = text.find('"', at + 1)
            continue
        if isinstance(value, str):
            spans.append((at, end))
            at = end
            continue
        at = text.find('"', at + 1)
    return spans


def _inside_prose(text: str, start: int, end: int) -> bool:
    """Is the value between `start` and `end` a word in a sentence?

    A scalar is prose when a letter butts against it on either side, or when
    a bare word follows it. `count: 42` is an answer; `"3 credits left"` is
    the number 3 inside a sentence.
    """
    before = text[start - 1] if start > 0 else ""
    if before.isalpha():
        return True
    rest = text[end:].lstrip()
    # The next word decides: `42` alone or `42,` is a value, `3 credits` is not.
    return bool(rest) and rest[0].isalpha()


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
