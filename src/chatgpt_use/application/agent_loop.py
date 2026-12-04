"""Agent loop: ChatGPT drives local tools (text protocol) until it answers.

`run` and `review` share this loop. The channel sends a message and returns the
assistant's reply text; the model is taught the tool protocol by
`application.tool_protocol.system_prompt`, and tool execution is injected so the
application layer stays free of adapter imports.

The loop holds ONE logical request on the channel: every step of a `run` is a
turn in the same conversation, because the context the model accumulates lives
there. Opening the tab per step would restart the conversation, and each open
costs the account a page load.

Transcribed from the Rust reference (`src/cmd/run.rs` → `agent_loop`), with the
bounds the review asked for: a cap per response as well as per workflow, and a
malformed envelope refused whole instead of half-executed.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ..domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from ..domain.models import CommandOutcome, ErrorInfo
from ..domain.packets import ToolResult
from .tool_protocol import parse_reply, render_results, system_prompt

__all__ = [
    "MAX_CALLS_PER_RESPONSE",
    "MAX_CALLS_PER_RUN",
    "REVIEW_EVIDENCE",
    "RUN_EVIDENCE",
    "AgentPorts",
    "Evidence",
    "run_agent_loop",
]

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

#: How many calls one response may ask for. `max_steps` bounds the ROUNDS; this
#: bounds the work inside one round, which a model could otherwise use to turn
#: one step into a thousand tool runs.
MAX_CALLS_PER_RESPONSE = 25

#: How many tool calls a whole workflow may run. Two independent bounds, because
#: a model can stay under the per-response cap for many rounds.
MAX_CALLS_PER_RUN = 200

#: How many malformed envelopes one run may produce before it gives up.
#:
#: A rejected envelope does not advance `max_steps` (it ran no tools), so
#: without a separate bound a model that always answers with bad JSON would be
#: asked to retry forever. A rejected reply is not a free turn.
MAX_INVALID_REPLIES = 5

#: `contract.json` → `tools.result.max_chars` is enforced by the executor; the
#: loop only decides what a call to an unoffered tool answers.
_UNAVAILABLE = "tool '{}' is not available here"

#: What the model is told when its envelope could not be used at all.
_BAD_ENVELOPE = (
    "That tool_calls block was rejected and NOTHING from it ran: {reason}. "
    "Re-emit the whole block as valid JSON with one object per call, each carrying a unique "
    "'id', a 'name', and an object 'input'."
)

#: Runs one blocking tool call and returns its result.
Execute = Callable[[str, dict[str, Any], str], Awaitable[ToolResult]]


class Send(Protocol):
    async def __call__(self, message: str) -> str: ...


@dataclass(frozen=True, slots=True)
class Evidence:
    """What a `completed` answer must rest on.

    The model writes its own text, so text is never evidence: an answer with
    no tool call behind it is the model talking, not the model reporting what
    it found. The criteria are per workflow and are checked against THIS run's
    calls only — never against a server-wide count, which another client's call
    would raise (and which cannot tell a rejected call from a real one).
    """

    #: At least one tool call must have SUCCEEDED.
    successful_call: bool = True
    #: Every one of these tools must have succeeded at least once.
    required: tuple[str, ...] = ()
    #: At least one of these tools must have succeeded at least once.
    required_any: tuple[str, ...] = ()


#: What `run` must have done before its answer may be `completed`.
RUN_EVIDENCE = Evidence()
#: What `review` must have done: the diff, and the code behind it. A review
#: that never fetched the diff, or never read a source file, is a review of
#: nothing — the model's own summary of a diff it did not fetch is a guess.
REVIEW_EVIDENCE = Evidence(required=("git_diff",), required_any=("read_file", "grep"))


@dataclass(frozen=True, slots=True)
class AgentPorts:
    """What the loop needs: one way to send, one way to run a tool.

    `execute` runs a blocking tool OFF the event loop. It is a callable rather
    than the runner itself so this layer does not import `anyio`: the
    composition root supplies the thread-offloading plumbing.

    `evidence` is what this run has to have done before its answer counts as
    `completed`; it is the workflow's, and it is local to this run.
    """

    send: Send
    execute: Execute
    max_steps: int
    say: Callable[[str], None]
    evidence: Evidence = RUN_EVIDENCE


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
    spent = 0
    invalid = 0
    # The evidence THIS run produced: the tools that succeeded, and how many
    # calls did. Local state, per run — a server-wide count would be raised by
    # another client's call and could not tell a real one from a rejected one.
    succeeded: set[str] = set()
    successful_calls = 0
    while True:
        reply = parse_reply(reply_text)
        if reply.is_error:
            # Nothing from that envelope ran, and it did not do any work — but
            # it did cost a model turn, so it is counted. `max_steps` alone
            # would let a model that never produces valid JSON loop forever,
            # because a rejected block never advances a step.
            invalid += 1
            if invalid > MAX_INVALID_REPLIES:
                raise AppError(
                    ErrorKind.unparseable,
                    f"the model produced {invalid} unusable tool_calls blocks in a row "
                    f"(last: {reply.error}); the limit is {MAX_INVALID_REPLIES}. Giving up.",
                )
            ports.say(
                f"[step {step + 1}] rejected tool_calls ({invalid}/{MAX_INVALID_REPLIES}): "
                f"{reply.error}"
            )
            reply_text = await ports.send(_BAD_ENVELOPE.format(reason=reply.error))
            continue
        if reply.is_text:
            missing = _missing_evidence(ports.evidence, successful_calls, succeeded)
            if missing:
                # The model answered without the work the answer claims to be
                # about. Reporting `completed` here would make the transcript
                # look like a finished run; `incomplete` says what is true.
                ports.say(f"[step {step}] not completed: {missing}")
                return CommandOutcome(
                    status=RequestStatus.incomplete,
                    text=reply.text or "",
                    error=ErrorInfo(
                        kind=ErrorKind.incomplete,
                        message=(
                            "the answer is not backed by the work this workflow requires: "
                            + missing
                        ),
                        submitted=Submitted.unknown,
                    ),
                )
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
        if len(reply.tool_calls) > MAX_CALLS_PER_RESPONSE:
            raise AppError(
                ErrorKind.error,
                f"a single reply asked for {len(reply.tool_calls)} tool calls; the limit is "
                f"{MAX_CALLS_PER_RESPONSE}. Nothing from it ran.",
            )
        if spent + len(reply.tool_calls) > MAX_CALLS_PER_RUN:
            raise AppError(
                ErrorKind.error,
                f"this run has already made {spent} tool calls and this reply asks for "
                f"{len(reply.tool_calls)} more; the limit is {MAX_CALLS_PER_RUN}. Nothing "
                "from it ran.",
            )
        for call in reply.tool_calls:
            ports.say(f"[step {step}] tool: {call.name}")
        results = [await _one_call(call, allowed, ports.execute) for call in reply.tool_calls]
        for call, result in zip(reply.tool_calls, results, strict=True):
            if result.ok:
                succeeded.add(call.name)
                successful_calls += 1
        spent += len(reply.tool_calls)
        reply_text = await ports.send(render_results(results))


def _missing_evidence(evidence: Evidence, successful_calls: int, succeeded: set[str]) -> str | None:
    """What this run is missing before its answer may be `completed`.

    `None` means the evidence is there. The wording names the gap, because an
    `incomplete` result that says only "incomplete" leaves the user with
    nothing to act on.
    """
    if evidence.successful_call and successful_calls == 0:
        return "no tool call succeeded"
    missing = [name for name in evidence.required if name not in succeeded]
    if missing:
        return "no successful call to " + ", ".join(missing)
    if evidence.required_any and not any(name in succeeded for name in evidence.required_any):
        return "no successful call to any of " + ", ".join(evidence.required_any)
    return None


async def _one_call(call: Any, allowed: set[str], execute: Execute) -> ToolResult:
    """One tool call, as the result the model sees next turn.

    The executor runs off the event loop: it may do file I/O, a recursive grep,
    a `git` subprocess or a shell command, and blocking the loop would stall
    cancellation and every other task in the process.
    """
    if call.name not in allowed:
        return ToolResult(id=call.id, ok=False, content=_UNAVAILABLE.format(call.name))
    try:
        return await execute(call.name, call.input, call.id)
    except Exception as exc:  # a tool failure is a result, not a crash
        return ToolResult(id=call.id, ok=False, content=str(exc))
