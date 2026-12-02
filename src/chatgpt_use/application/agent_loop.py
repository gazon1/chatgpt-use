"""Agent loop: ChatGPT drives local tools (text protocol) until it answers.

`run` and `review` share this loop. The channel sends a message and returns
the assistant's reply text; the model is taught the tool protocol by
`application.tool_protocol.system_prompt`, and tool execution is injected so
the application layer stays free of adapter imports.

The loop holds ONE logical request on the channel: every step of a `run` is a
turn in the same conversation, because the context the model accumulates lives
there. Opening the tab per step would restart the conversation, and each open
costs the account a page load.

Transcribed from the Rust reference (`src/cmd/run.rs` → `agent_loop`).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ..domain.errors import AppError, ErrorKind, RequestStatus
from ..domain.models import CommandOutcome
from ..domain.packets import ToolResult
from .tool_protocol import parse_reply, render_results, system_prompt

__all__ = ["AgentPorts", "run_agent_loop"]

#: The one-shot nudge for a model that opens with prose instead of a call.
#:
#: Single-line, with NO code fence: the composer's markdown handling mangles a
#: fenced block, and the parser also scans for a bare balanced `{...}`, so a
#: one-liner is the robust shape to ask for.
_NUDGE = (
    "You did not emit a tool call. This is NOT a chat — a controller program on the user's "
    "machine executes your tool calls for real and returns the results. As a one-time "
    "connection check, reply with EXACTLY this single line and nothing else (no code fence, "
    'no commentary): {"tool_calls":[{"id":"call_0","name":"list_dir","input":{"path":"."}}]}  '
    "After you receive its result, keep going on the original task by replying with the same "
    "single-line JSON shape for each tool call."
)

#: `contract.json` → `tools.result.max_chars` is enforced by the executor; the
#: loop only decides what a call to an unoffered tool answers.
_UNAVAILABLE = "tool '{}' is not available here"


class ToolRunner(Protocol):
    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> ToolResult: ...


class Send(Protocol):
    async def __call__(self, message: str) -> str: ...


@dataclass(frozen=True, slots=True)
class AgentPorts:
    """What the loop needs: one way to send, one way to run a tool."""

    send: Send
    executor: ToolRunner
    max_steps: int
    say: Callable[[str], None]


async def run_agent_loop(
    task: str, tool_specs: list[dict[str, Any]], ports: AgentPorts
) -> CommandOutcome:
    """Seed the task, then drive tool calls until a plain-text answer.

    A tool call to a name the caller did not offer is answered with an error,
    never executed: that is what keeps `review` to the read-only set even if
    the model asks for `bash`.
    """
    allowed = {spec["name"] for spec in tool_specs}
    reply_text = await ports.send(system_prompt(tool_specs, task))

    if parse_reply(reply_text).is_text:
        # One shot. Turn 1 normally calls a tool on its own; this is the
        # fallback for a model that still opens with prose.
        ports.say("[prime] no tool call on turn 1 — sending a connection-check nudge")
        reply_text = await ports.send(_NUDGE)

    step = 0
    while True:
        reply = parse_reply(reply_text)
        if reply.is_text:
            return CommandOutcome(status=RequestStatus.completed, text=reply.text or "")
        step += 1
        if step > ports.max_steps:
            ports.say(
                f"[step {step}] max-steps limit ({ports.max_steps}) reached without a final "
                "answer; stopping."
            )
            raise AppError(
                ErrorKind.error,
                f"max-steps limit ({ports.max_steps}) reached without a final answer",
            )
        for call in reply.tool_calls:
            ports.say(f"[step {step}] tool: {call.name}")
        results = [_one_call(call, allowed, ports.executor) for call in reply.tool_calls]
        reply_text = await ports.send(render_results(results))


def _one_call(call: Any, allowed: set[str], executor: ToolRunner) -> ToolResult:
    """One tool call, as the result the model sees next turn."""
    if call.name not in allowed:
        return ToolResult(id=call.id, ok=False, content=_UNAVAILABLE.format(call.name))
    return executor.execute(call.name, call.input, call_id=call.id)
