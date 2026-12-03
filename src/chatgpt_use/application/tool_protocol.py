"""Text tool-call protocol: prompt, parse, and render for the agent loop.

Web ChatGPT has no native function calling. The prompt advertises the tool
catalog and the model replies with a fenced ```json tool_calls block or plain
text. The prompt shape is the Rust reference `protocol::system_prompt` so the
serve endpoint and the local agent loop speak the same protocol.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..domain.packets import ToolResult

__all__ = ["Reply", "ToolCall", "parse_reply", "render_results", "system_prompt"]


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Reply:
    text: str | None = None
    tool_calls: tuple[ToolCall, ...] = ()
    #: Why an envelope that carried `tool_calls` could not be used.
    error: str | None = None

    @property
    def is_text(self) -> bool:
        return self.text is not None

    @property
    def is_tools(self) -> bool:
        return self.text is None and self.error is None

    @property
    def is_error(self) -> bool:
        return self.error is not None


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

[delegation] Read pyproject.toml and report the version.
you →
```json
{"tool_calls":[{"id":"call_1","name":"read_file","input":{"path":"pyproject.toml"}}]}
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

_TAIL = """

## Begin

Emit your first tool_calls block now. Do not greet, explain, or ask for files."""


def _spec(tool: Mapping[str, Any]) -> dict[str, Any]:
    schema = tool.get("input_schema")
    return {
        "name": str(tool.get("name", "")),
        "description": str(tool.get("description", "")),
        "input_schema": schema if isinstance(schema, Mapping) else {},
    }


def system_prompt(tools: Sequence[Mapping[str, Any]], task: str) -> str:
    """The prompt that teaches the model the text tool-call protocol."""
    catalog = json.dumps([_spec(tool) for tool in tools], indent=2, ensure_ascii=False)
    return f"{_HEAD}{task}{_BODY}{catalog}{_TAIL}"


def parse_reply(text: str) -> Reply:
    """The reply as a final answer, or as the calls it asks for.

    A malformed call rejects the WHOLE envelope rather than being dropped. The
    Rust reference fails the parse on a bad call (`serde` refuses the envelope),
    and a partial run is worse than a refused one: the model asked for three
    actions, two happen, the third silently does not, and nothing asked it why.
    So an unusable call becomes a `Reply.error` the loop feeds back as one
    validation message, and the next turn re-emits a valid block.
    """
    envelope = _find_envelope(text)
    if envelope is None:
        return Reply(text=text)
    raw_calls = envelope.get("tool_calls")
    if not isinstance(raw_calls, list) or not raw_calls:
        return Reply(text=text)
    calls: list[ToolCall] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, dict):
            return Reply(error=f"tool_calls[{index}] is not an object")
        name = raw.get("name")
        if not isinstance(name, str) or not name:
            return Reply(error=f"tool_calls[{index}] has no 'name'")
        call_id = raw.get("id")
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call_{index}"
        if call_id in seen:
            # Two results would be ambiguous for the same id.
            return Reply(error=f"duplicate call id {call_id!r}")
        seen.add(call_id)
        input_obj = raw.get("input")
        if input_obj is None:
            for alias in ("arguments", "parameters", "args"):
                if alias in raw:
                    input_obj = raw.get(alias)
                    break
        if input_obj is None:
            input_obj = {}
        if not isinstance(input_obj, dict):
            return Reply(error=f"tool_calls[{index}] ('{name}') has a non-object 'input'")
        calls.append(ToolCall(id=call_id, name=name, input=input_obj))
    return Reply(tool_calls=tuple(calls))


def _find_envelope(text: str) -> dict[str, Any] | None:
    # Prefer fenced json blocks, but also accept rendered/bare envelopes.
    fence = re.compile(r"(?s)```[jJ][sS][oO][nN]\s*\n(.*?)\n?```")
    for match in fence.finditer(text):
        candidate = match.group(1).strip()
        obj = _try_envelope(candidate)
        if obj is not None:
            return obj
    # Balanced object scan.
    i = 0
    while i < len(text):
        start = text.find("{", i)
        if start == -1:
            break
        end = _balanced_object_end(text, start)
        if end is None:
            break
        candidate = text[start:end]
        if "tool_calls" in candidate:
            obj = _try_envelope(candidate)
            if obj is not None:
                return obj
        i = start + 1
    return None


def _try_envelope(candidate: str) -> dict[str, Any] | None:
    try:
        value = json.loads(candidate)
    except Exception:
        return None
    if not isinstance(value, dict):
        return None
    calls = value.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        return None
    return value


def _balanced_object_end(text: str, start: int) -> int | None:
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


def render_results(results: list[ToolResult]) -> str:
    if not results:
        return "No tool results."
    out = ["Tool results:\n"]
    for result in results:
        status = "ok" if result.ok else "error"
        out.append(f"### Result for `{result.id}` ({status})\n")
        out.append(result.content)
        out.append("")
    out.append("Continue: call more tools as needed, or respond with plain text when done.")
    return "\n".join(out).rstrip()
