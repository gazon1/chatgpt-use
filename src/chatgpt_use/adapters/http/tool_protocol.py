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

The parse side — reading a tool call back out of the reply — belongs to the
browser channel and lands with #15; the endpoint's turn is injected and
answers with the content blocks themselves.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

__all__ = ["system_prompt"]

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


def _spec(tool: Mapping[str, Any]) -> dict[str, Any]:
    """One tool of the catalog: the name, the description, the input schema."""
    schema = tool.get("input_schema")
    return {
        "name": str(tool.get("name", "")),
        "description": str(tool.get("description", "")),
        "input_schema": schema if isinstance(schema, Mapping) else {},
    }


def system_prompt(tools: Sequence[Mapping[str, Any]], task: str) -> str:
    """The prompt that teaches the model the tool protocol.

    `tools` are the tools of the request; `task` is what the user wants. The
    catalog carries the input schema of every tool — the model cannot call a
    tool whose arguments it cannot see.
    """
    catalog = json.dumps([_spec(tool) for tool in tools], indent=2, ensure_ascii=False)
    return f"{_HEAD}{task}{_BODY}{catalog}{_TAIL}"
