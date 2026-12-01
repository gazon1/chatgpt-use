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

The parse side is here too (`parse_reply`, `find_envelope`): a port of the Rust
reference's round trip. It has to be, because the channel returns TEXT — the
reply as ChatGPT wrote it — and an Anthropic client only acts on a `tool_use`
block. Without the parse, the endpoint advertises a workflow it cannot perform.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import jsonschema

__all__ = ["Reply", "ToolCall", "parse_reply", "system_prompt", "validate_calls"]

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


def _spec(tool: Any) -> dict[str, Any]:
    """One tool of the catalog: the name, the description, the input schema."""
    description = _field(tool, "description")
    return {
        "name": name_of(tool),
        "description": description if isinstance(description, str) else "",
        "input_schema": dict(schema_of(tool)),
    }


def system_prompt(tools: Sequence[Any], task: str) -> str:
    """The prompt that teaches the model the tool protocol.

    `tools` are the tools of the request; `task` is what the user wants. The
    catalog carries the input schema of every tool — the model cannot call a
    tool whose arguments it cannot see.
    """
    catalog = json.dumps([_spec(tool) for tool in tools], indent=2, ensure_ascii=False)
    return f"{_HEAD}{task}{_BODY}{catalog}{_TAIL}"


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


def parse_reply(assistant_text: str, *, tools: Sequence[Mapping[str, Any]] = ()) -> Reply:
    """Parse one assistant message into a `Reply`.

    This runs on RENDERED text — the `innerText` scraped from the page — not on
    markdown source. By the time a reply reaches us the ```json fence has been
    rendered away into a code block whose text is the JSON itself, so a
    fence-matching regex never matched a real reply and every tool call was
    misread as a plain final answer. So: scan for a balanced JSON object that
    actually carries `tool_calls`, wherever it sits.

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
    raw_calls: Sequence[Mapping[str, Any]], *, tools: Sequence[Any] = ()
) -> tuple[ToolCall, ...] | None:
    """The calls of an envelope, or `None` when any of them is malformed.

    All or nothing on purpose: a partially valid batch would have the caller
    run some calls and drop others, with no way to tell that happened.
    """
    advertised = {name_of(tool): schema_of(tool) for tool in tools}
    advertised.pop("", None)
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
        schema = advertised.get(name)
        if schema and not _fits(dict(arguments), schema):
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
    """
    body = _unwrap(text)
    if body is None or not body.startswith("{"):
        return None
    end = balanced_object_end(body, 0)
    if end is None or body[end:].strip():
        # Trailing content means this object was not the whole answer.
        return None
    try:
        parsed = json.loads(body)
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
_FENCE = re.compile(r"^```[A-Za-z0-9_-]*\s*\n(.*?)\n?```$", re.DOTALL)

#: The language label the page renders in place of a fence, on its own line.
_LABEL = re.compile(r"^[ \t]*(?:json|JSON)[ \t]*\n")


def _unwrap(text: str) -> str | None:
    """The envelope text of a reply, once its fence or label is peeled off.

    `None` means the reply is not shaped like an envelope at all — which is the
    common case, and the caller treats it as prose.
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


def balanced_object_end(text: str, start: int) -> int | None:
    """The index just past the `}` closing the object that opens at `start`.

    Brace-counting alone is not enough: a brace inside a string literal (a tool
    argument holding `{`, a regex, a code snippet) would unbalance the count, so
    string literals and their escapes are skipped.
    """
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _fits(arguments: dict[str, Any], schema: Mapping[str, Any]) -> bool:
    """Do these arguments satisfy the tool's declared `input_schema`?

    A schema that cannot be used is not a reason to accept everything: it is
    the caller's bug, and checking it here is the only place it can be told.
    """
    try:
        jsonschema.validate(instance=arguments, schema=dict(schema))
    except jsonschema.ValidationError:
        return False
    except jsonschema.SchemaError:
        # An unusable schema means the call cannot be shown to fit it.
        return False
    return True


def _input_of(raw: Mapping[str, Any]) -> Any:
    """The argument bag of one call, under whichever key the model used."""
    for key in _INPUT_KEYS:
        if key in raw:
            return raw[key]
    # A no-argument tool: the reference tolerates the bag being omitted.
    return {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""
