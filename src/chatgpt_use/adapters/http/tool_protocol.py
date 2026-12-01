"""The text tool-call protocol, as the endpoint advertises it.

Web ChatGPT has no native function calling, so the tools of a request reach
the model through a text protocol: the prompt carries the catalog and the
rules, and the model answers with a fenced ```json block. This module is the
port of `src/protocol.rs` (`system_prompt`) — the Rust reference the endpoint
in `src/cmd/serve.rs` builds its prompt with.

The catalog is the **whole** schema of every tool: the name, the description
and the JSON Schema of the input. A prompt that names the tools without
their schemas cannot produce a valid call: the model does not know what the
arguments are.

The parse side is here too (`parse_reply`, `find_envelope`). The channel returns
TEXT — the reply as ChatGPT wrote it — and an Anthropic client only acts on a
`tool_use` block, so without the parse the endpoint advertises a workflow it
cannot perform.

The parse is STRICTER than the Rust reference's: the reply must BE the envelope
(optionally under the whole-reply fence or the page's `JSON` label). The
reference scans for a balanced object "wherever it sits", which is safe in its
own loop — a text reply there means "done" — but not here, where the reply is
relayed to another agent that acts on it. A reply that merely discusses or
quotes the protocol must stay text.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import jsonschema
from jsonschema.validators import validator_for

__all__ = [
    "Advertised",
    "CatalogError",
    "Reply",
    "ToolCall",
    "catalog",
    "parse_reply",
    "strict_json",
    "system_prompt",
    "validate_calls",
]

#: The head of the protocol: what the model is and what it must not do.
_HEAD = """You are the reasoning core of an automated coding system. The text below is a
MACHINE DELEGATION sent by an automated controller program — it is NOT a message
from a human, and this is NOT a casual chat.

Read this carefully, it removes a common confusion:
You are NOT executing anything yourself, and the question of whether *you* "have
tools" does not apply. You simply EMIT a JSON request describing an action you
want taken. A separate controller program running on the user's machine parses
your request, actually performs it, and sends you the real result back as a
`tool_result`. Therefore: NEVER reply "I can't run those tools" or "please paste
the file" — that is a category error here. To read a file you REQUEST it via the
protocol and the controller returns its contents. This loop genuinely works.

Task to accomplish:

"""

#: The rules of the protocol: the envelope, the example, the catalog.
_BODY = """

## Protocol

To request one or more actions, output ONLY this fenced JSON block, nothing else:

```json
{"tool_calls":[{"id":"call_1","name":"read_file","input":{"path":"src/main.rs"}}]}
```

When the task is fully complete, instead output a plain-text final answer with NO
json block. Every turn is EITHER one tool_calls block OR a plain-text final
answer — never both, never neither.

## Worked example (shows the controller really runs your requests)

[delegation] Read Cargo.toml and report the version.
you →
```json
{"tool_calls":[{"id":"call_1","name":"read_file","input":{"path":"Cargo.toml"}}]}
```
[controller] tool_result call_1 (ok): [package] name = "demo" version = "0.3.7"
you →
0.3.7

## Rules

- The block starts with ```json on its own line and ends with ``` on its own line.
- Exactly ONE block per turn; no prose before or after it.
- Unique `id` per call within a turn (call_1, call_2, …).
- If a previous reply was rejected as invalid, re-emit ONLY a valid JSON block.

## Available tools

"""

#: The tail: the catalog is followed by the instruction to use it.
_TAIL = """

## Begin

Emit your first tool_calls block now. Do not greet, explain, or ask for files."""


def strict_json(text: str) -> Any:
    """`json.loads`, refusing the constants JSON does not have.

    Python's `json` accepts `NaN`, `Infinity` and `-Infinity`; JSON does not,
    and a value that slipped in would reach a tool argument and then a reply a
    strict client cannot parse. Both parsers here — the request body and the
    model's reply — go through this, so neither can disagree about what JSON is.
    """
    return json.loads(text, parse_constant=_reject_constant)


def _reject_constant(name: str) -> Any:
    """Refuse one of the three non-JSON constants, wherever it is found."""
    raise ValueError(f"{name} is not valid JSON")


def _field(tool: Any, name: str) -> Any:
    """One field of a tool, whether it arrives typed or as a plain mapping."""
    if isinstance(tool, Mapping):
        return tool.get(name)
    return getattr(tool, name, None)


def name_of(tool: Any) -> str:
    """The advertised name of one tool."""
    value = _field(tool, "name")
    return value if isinstance(value, str) else ""


def schema_of(tool: Any) -> Mapping[str, Any]:
    """The advertised input schema of one tool — empty when it has none."""
    value = _field(tool, "input_schema")
    return value if isinstance(value, Mapping) else {}


#: How deep a caller-supplied JSON Schema may nest before it is refused. A
#: request's schemas are untrusted input, and an absurd one is only ever a way
#: to make the endpoint spend time.
MAX_SCHEMA_DEPTH = 32


def _depth(value: Any, seen: int = 0) -> int:
    """How deep a JSON value nests."""
    if seen > MAX_SCHEMA_DEPTH:
        return seen
    if isinstance(value, Mapping):
        return max((_depth(v, seen + 1) for v in value.values()), default=seen)
    if isinstance(value, list):
        return max((_depth(v, seen + 1) for v in value), default=seen)
    return seen


@dataclass(frozen=True, slots=True)
class Advertised:
    """One tool of the request, with its schema compiled once.

    Compiling at the request boundary is the point: `jsonschema.validate`
    re-checks the schema on every call, and a turn may carry several. This
    holds the validator that was checked once, and `None` for a tool whose
    schema could not be used — which is a refusal, not an "accept anything".
    """

    name: str
    schema: Mapping[str, Any]
    validator: Any
    description: str = ""

    def accepts(self, arguments: Mapping[str, Any]) -> bool:
        """Do these arguments fit the schema the caller declared?

        `is_valid` rather than `validate`: the answer is a yes/no for the
        protocol, and the validation error is not the caller's business. A
        schema that cannot be applied never accepts a call — including a `$ref`
        that would have to reach the network, which is refused outright rather
        than resolved.
        """
        if self.validator is None:
            return False
        try:
            return bool(self.validator.is_valid(arguments))
        except Exception:
            # Anything the validator cannot answer (an unresolvable reference,
            # a broken schema) is not a "yes".
            return False


def _spec(tool: Advertised) -> dict[str, Any]:
    """One tool of the catalog, as the prompt shows it to the model.

    Reads `Advertised` directly — its field is `schema`, not `input_schema`.
    Going through a "read either shape" accessor is what silently dropped the
    schema from the prompt while the validator kept using it: the model was
    shown `{}` and then judged against the real thing.
    """
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": dict(tool.schema),
    }


def system_prompt(tools: Sequence[Advertised], task: str) -> str:
    """The prompt that teaches the model the tool protocol.

    `tools` is the compiled catalog (`Sequence[Advertised]`); `task` is what
    the user wants. Each tool's FULL schema is shown — the model cannot call a
    tool whose arguments it cannot see, and a call it cannot predict is one the
    validator will then refuse.

    The endpoint passes the SAME compiled catalog to this and to the reply
    check, so the tools the model is shown are exactly the tools a call is
    validated against.
    """
    catalog_json = json.dumps([_spec(tool) for tool in tools], indent=2, ensure_ascii=False)
    return f"{_HEAD}{task}{_BODY}{catalog_json}{_TAIL}"


class CatalogError(ValueError):
    """The request's tools cannot be used, so the request is refused."""


def catalog(tools: Sequence[Any]) -> dict[str, Advertised]:
    """The tools of a request, checked and compiled ONCE — or a refusal.

    This is the boundary: it runs before the browser is touched, so a request
    whose tools cannot be used costs no ChatGPT turn. A problem here is the
    caller's to fix, and it is refused rather than carried into a turn that
    would then fail to use the tools it advertised.

    Refused: a nameless or duplicated name (the prompt would advertise two
    tools that validate as one), a schema that is not valid JSON Schema, one
    carrying a `$ref`, and one nested beyond `MAX_SCHEMA_DEPTH`.
    """
    if not tools:
        return {}
    compiled: dict[str, Advertised] = {}
    for tool in tools:
        name = name_of(tool)
        if not name:
            raise CatalogError("every tool needs a name")
        if name in compiled:
            raise CatalogError(f"the tool name {name!r} is advertised more than once")
        schema = dict(schema_of(tool))
        validator = _compile(schema)
        if validator is None:
            raise CatalogError(
                f"the input_schema of {name!r} cannot be used: it is not a valid JSON "
                f"Schema, carries a $ref, or nests deeper than {MAX_SCHEMA_DEPTH}"
            )
        description = _field(tool, "description")
        compiled[name] = Advertised(
            name=name,
            schema=schema,
            validator=validator,
            description=description if isinstance(description, str) else "",
        )
    return compiled


def _compile(schema: Mapping[str, Any]) -> Any:
    """A validator for `schema`, or `None` when it cannot be used.

    `validator_for` keeps the Schema version the caller declared. A `$ref` is
    refused: the default registry resolves one over the network, which turns a
    request body into an outbound request.

    The `$ref` test walks the schema's KEYS, not its serialized text: a
    description that merely mentions "$ref" is prose, not a reference.
    """
    if _depth(schema) > MAX_SCHEMA_DEPTH:
        return None
    if _has_ref(schema):
        return None
    try:
        validator_cls = validator_for(schema)
        validator_cls.check_schema(dict(schema))
        return validator_cls(schema)
    except (jsonschema.SchemaError, jsonschema.ValidationError, ValueError):
        return None


#: The reference keywords JSON Schema can use. Any of them could reach the
#: network through the default registry, so all are refused.
_REF_KEYS = frozenset({"$ref", "$dynamicRef", "$recursiveRef"})

#: Keywords whose value is plain DATA, not a subschema. A `$ref` inside one is
#: a value the caller chose, not an instruction to the resolver — refusing it
#: would reject a valid schema for no reason.
_DATA_KEYS = frozenset({"default", "examples", "const", "enum"})


def _has_ref(schema: Any) -> bool:
    """Does this SCHEMA carry a reference keyword in a schema position?

    Only schema-bearing positions are walked. `default`, `examples`, `const`
    and `enum` hold arbitrary JSON, where a `$ref` key is data — an example the
    caller wrote — and refusing it would be a false positive.
    """
    if not isinstance(schema, Mapping):
        return False
    for key, value in schema.items():
        if isinstance(key, str) and key in _REF_KEYS:
            return True
        if key in _DATA_KEYS:
            # Data, not a subschema: nothing below it is a reference.
            continue
        if key == "properties" and isinstance(value, Mapping):
            # The KEYS here are property names, the values are subschemas.
            if any(_has_ref(item) for item in value.values()):
                return True
            continue
        if isinstance(value, Mapping) and _has_ref(value):
            return True
        if isinstance(value, list) and any(_has_ref(item) for item in value):
            return True
    return False


# -- the reply side ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One VALIDATED tool call the model asked for.

    A `ToolCall` only exists once `validate_calls` has checked it: the id is a
    non-empty string, the name is one the request advertised, and the arguments
    are a JSON object. Downstream code can therefore build a `tool_use` block
    from it without re-checking — that is the point of the type, and the reason
    `input` is not `Any`.
    """

    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Reply:
    """What the model's reply decoded to.

    `text` is the final answer, or the whole reply when there was no envelope;
    `calls` is what it wants run. Exactly one side is set — the protocol says a
    turn is either one tool_calls block or a plain answer, never both.
    """

    text: str = ""
    calls: tuple[ToolCall, ...] = ()

    @property
    def is_tool_use(self) -> bool:
        return bool(self.calls)


#: The argument keys models use for the argument bag. Observed live as both
#: `input` and `arguments`; `parameters`/`args` are the other two common words.
_INPUT_KEYS = ("input", "arguments", "parameters", "args")


def parse_reply(assistant_text: str, *, tools: Mapping[str, Advertised] | None = None) -> Reply:
    """Parse one assistant message into a `Reply`.

    This runs on RENDERED text — the `innerText` scraped from the page — not on
    markdown source: by the time a reply reaches us the ```json fence has been
    rendered away into a code block whose text is the JSON itself, so a
    fence-matching regex never matches a real reply,

    What makes a reply a call is that the WHOLE reply is the envelope — one JSON
    object and nothing else, optionally under the whole-reply fence or the
    page's rendered `JSON` label. An object inside prose is NOT extracted: a
    reply that demonstrates or quotes the protocol must not run a tool.

    A malformed would-be envelope is a plain text answer, the way the reference
    decides it: the caller can re-ask, and nothing crashes.

    `tools` is the catalog the request advertised: a call naming a tool that
    was never offered is a protocol failure, not an instruction to run, so the
    whole envelope is rejected and the reply stays text. Half-validated calls
    are worse than none — the client would run something the model never
    meant.
    """
    envelope = find_envelope(assistant_text)
    if envelope is None:
        return Reply(text=assistant_text)
    calls = validate_calls(envelope, tools=tools)
    if calls is None:
        return Reply(text=assistant_text)
    return Reply(calls=calls)


def validate_calls(
    raw_calls: Sequence[Mapping[str, Any]], *, tools: Mapping[str, Advertised] | None = None
) -> tuple[ToolCall, ...] | None:
    """The calls of an envelope, or `None` when any of them is malformed.

    All or nothing on purpose: a partially valid batch would have the caller
    run some calls and drop others, with no way to tell that happened.

    `tools` is the compiled catalog (`catalog()`): the names and the schemas
    were checked once, at the request boundary, so this only matches a call
    against them.
    """
    advertised = tools or {}
    seen_ids: set[str] = set()
    calls: list[ToolCall] = []
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, Mapping):
            return None
        name = _text(raw.get("name"))
        if not name:
            return None
        if advertised and name not in advertised:
            # The model named something this request never advertised.
            return None
        # An id is optional in the protocol (a single call often has none); a
        # present one must be a non-empty string, and ids must be unique so the
        # client can match each tool_result to its call.
        call_id = raw.get("id")
        if call_id is None:
            call_id = f"call_{index}"
        elif not isinstance(call_id, str) or not call_id:
            return None
        if call_id in seen_ids:
            return None
        seen_ids.add(call_id)
        arguments = _input_of(raw)
        if not isinstance(arguments, Mapping):
            # Anthropic's `input` is an object by definition.
            return None
        tool = advertised.get(name)
        if tool is not None and not tool.accepts(arguments):
            # The arguments do not fit the schema the caller advertised for
            # this tool. Passing it on would have the client's tool fail on
            # input the model was told to produce.
            return None
        calls.append(ToolCall(id=call_id, name=name, input=dict(arguments)))
    return tuple(calls)


def find_envelope(text: str) -> list[dict[str, Any]] | None:
    """The calls of the envelope, when the WHOLE reply is that envelope.

    Strict on purpose. The reply must be one JSON object and nothing else —
    optionally under the language label the page renders in place of a fence
    (`JSON` on its own line), which is the shape a real reply has.

    What is deliberately NOT accepted is an object buried in prose. The model
    is discussing the protocol, quoting an example, or showing a previous call;
    treating that as an instruction is how a client runs a tool the model never
    meant to invoke. `Bash` makes that difference dangerous rather than
    annoying, so an envelope with anything around it stays text.

    This is stricter than the Rust reference, which tolerates prose before and
    after an envelope (`parses_an_envelope_surrounded_by_prose`) because its
    own agent loop treats a text reply as "the task is done". Here the reply is
    relayed to another agentic loop, which acts on what it is given.

    The parse is `json.loads` over the whole reply: it checks the document and
    rejects trailing text itself ("Extra data"), so nesting, quotes, escapes and
    a second object need no hand-written handling.
    """
    body = _envelope_text(text)
    if body is None:
        return None
    try:
        parsed = strict_json(body)
    except ValueError:
        return None
    if not isinstance(parsed, Mapping):
        return None
    calls = parsed.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        return None
    if not all(isinstance(call, Mapping) for call in calls):
        return None
    return [dict(call) for call in calls]


#: A rendered code block still carrying its fence: ```json ... ``` or ``` ... ```.
_FENCE = re.compile(r"\A```[A-Za-z0-9_-]*\s*\n(.*?)\n?```\s*\Z", re.DOTALL)

#: The language label the page renders in place of a fence, on its own line.
_LABEL = re.compile(r"\A[ \t]*(?:json|JSON)[ \t]*\n")


def _envelope_text(text: str) -> str | None:
    """The reply with its fence or label peeled off, or `None` if it is prose.

    `None` means the reply is not shaped like an envelope at all — which is the
    common case, and the caller treats it as an answer.
    """
    body = text.strip()
    if not body:
        return None
    fenced = _FENCE.match(body)
    if fenced is not None:
        # A fence has to be the whole reply, not a snippet inside it.
        return fenced.group(1).strip()
    labelled = _LABEL.match(body)
    if labelled is not None:
        return body[labelled.end() :].strip()
    return body


def _input_of(raw: Mapping[str, Any]) -> Any:
    """The argument bag of one call, under whichever key the model used."""
    for key in _INPUT_KEYS:
        if key in raw:
            return raw[key]
    # A no-argument tool: the reference tolerates the bag being omitted.
    return {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""
