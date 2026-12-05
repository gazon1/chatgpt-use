"""`run`: the bounded tool-call loop (issue #17).

The loop is decided offline: a fake channel answers from a script, and a fake
executor records what it was asked to run. Nothing here touches ChatGPT.

`src/cmd/run.rs` → `agent_loop` is the reference: the seed prompt, the one-shot
priming nudge, the max-steps cap, the refusal to run a tool nobody offered, and
a plain-text reply ending the loop.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from chatgpt_use.application.agent_loop import AgentPorts, run_agent_loop
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus
from chatgpt_use.domain.packets import ToolResult


def _calls(*calls: tuple[str, str, dict[str, Any]]) -> str:
    """A fenced tool-call block, the way the model writes it."""
    body = {"tool_calls": [{"id": i, "name": n, "input": a} for i, n, a in calls]}
    return "```json\n" + json.dumps(body) + "\n```"


@dataclass
class ScriptedChannel:
    """A channel that answers each send from a script, and records the rest."""

    replies: list[str]
    sent: list[str] = field(default_factory=list)

    async def __call__(self, message: str) -> str:
        self.sent.append(message)
        if len(self.sent) > len(self.replies):
            raise AssertionError(f"more sends than scripted replies: {message[:120]!r}")
        return self.replies[len(self.sent) - 1]


@dataclass
class RecordingExecutor:
    """Records the calls and answers each with a fixed text.

    `execute` is the awaitable the loop is handed: in the product it wraps the
    blocking runner in a worker thread.
    """

    results: list[ToolResult] = field(default_factory=list)
    seen: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def execute(self, name: str, arguments: dict[str, Any], call_id: str) -> ToolResult:
        self.seen.append((name, arguments))
        result = ToolResult(id=call_id, ok=True, content=f"output of {name}")
        self.results.append(result)
        return result


SPECS = [
    {
        "name": "read_file",
        "description": "read",
        "input_schema": {"type": "object", "properties": {}},
    }
]


def _ports(
    channel: ScriptedChannel,
    executor: RecordingExecutor,
    *,
    max_steps: int = 4,
    say: list[str] | None = None,
) -> AgentPorts:
    return AgentPorts(
        send=channel,
        execute=executor.execute,
        max_steps=max_steps,
        say=(say if say is not None else []).append,
    )


def test_a_prose_reply_with_no_tool_call_is_not_completed() -> None:
    """The first reply is prose, so it costs one nudge; the next reply is prose
    too, and no tool ever ran.

    The model writes its own text, so a text reply is the model TALKING, not
    the model reporting work it did. Answering "completed" here made a run
    that touched nothing look finished (review P1).
    """
    channel = ScriptedChannel(["prose", "the answer after the nudge"])
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, RecordingExecutor())))
    assert outcome.status is RequestStatus.incomplete
    assert outcome.text == "the answer after the nudge"
    assert len(channel.sent) == 2, "the seed and the one-shot nudge"


def test_the_seed_prompt_carries_the_catalog_and_the_task() -> None:
    channel = ScriptedChannel(["done", "done"])
    asyncio.run(run_agent_loop("fix the bug", SPECS, _ports(channel, RecordingExecutor())))
    seed = channel.sent[0]
    assert "fix the bug" in seed
    assert "read_file" in seed
    assert "tool_calls" in seed


def test_a_tool_call_runs_and_its_result_goes_back() -> None:
    channel = ScriptedChannel([_calls(("c1", "read_file", {"path": "a"})), "done"])
    executor = RecordingExecutor()
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert outcome.text == "done"
    assert executor.seen == [("read_file", {"path": "a"})]
    assert "output of read_file" in channel.sent[1]
    assert "c1" in channel.sent[1]


def test_several_calls_in_one_turn_all_run() -> None:
    channel = ScriptedChannel(
        [_calls(("c1", "read_file", {"path": "a"}), ("c2", "read_file", {"path": "b"})), "done"]
    )
    executor = RecordingExecutor()
    asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert [path for _name, path in executor.seen] == [{"path": "a"}, {"path": "b"}]


def test_a_tool_nobody_offered_is_refused_not_run() -> None:
    """`review` offers the read-only set; `bash` must not reach the executor."""
    channel = ScriptedChannel([_calls(("c1", "bash", {"command": "rm -rf /"})), "done"])
    executor = RecordingExecutor()
    asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert executor.seen == []
    assert "not available here" in channel.sent[1]


def test_the_priming_nudge_fires_once_for_a_prose_first_reply() -> None:
    channel = ScriptedChannel(["I would be happy to help", "unused"])
    say: list[str] = []
    asyncio.run(run_agent_loop("task", SPECS, _ports(channel, RecordingExecutor(), say=say)))
    assert len(channel.sent) == 2
    assert "connection check" in channel.sent[1]
    assert any("no tool call on turn 1" in line for line in say)


def test_a_reply_that_is_still_prose_after_the_nudge_ends_the_loop() -> None:
    """One nudge, never a loop of them: a second prose reply is the answer."""
    channel = ScriptedChannel(["prose", "still prose"])
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, RecordingExecutor())))
    assert outcome.text == "still prose"
    assert len(channel.sent) == 2


def test_max_steps_stops_the_loop() -> None:
    channel = ScriptedChannel([_calls(("c1", "read_file", {"path": "a"}))] * 10)
    with pytest.raises(AppError) as caught:
        asyncio.run(
            run_agent_loop("task", SPECS, _ports(channel, RecordingExecutor(), max_steps=2))
        )
    assert "max-steps limit (2)" in caught.value.message


def test_the_step_counter_is_reported() -> None:
    say: list[str] = []
    channel = ScriptedChannel(
        [
            _calls(("c1", "read_file", {"path": "a"})),
            _calls(("c2", "read_file", {"path": "b"})),
            "done",
        ]
    )
    asyncio.run(run_agent_loop("task", SPECS, _ports(channel, RecordingExecutor(), say=say)))
    assert "[step 1] tool: read_file" in say
    assert "[step 2] tool: read_file" in say


def test_a_non_dict_input_rejects_the_whole_envelope() -> None:
    """A malformed call runs nothing, and the model is told to re-emit."""
    bad = '```json\n{"tool_calls":[{"id":"c1","name":"read_file","input":"a"}]}\n```'
    channel = ScriptedChannel([bad, "done"])
    executor = RecordingExecutor()
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert executor.seen == [], "nothing from a rejected envelope runs"
    assert "non-object 'input'" in channel.sent[1]
    assert outcome.text == "done"


def test_an_empty_call_list_is_not_a_request_to_act() -> None:
    """An envelope with an empty `tool_calls` runs nothing and is prose."""
    channel = ScriptedChannel(['{"tool_calls":[]}', "done"])
    executor = RecordingExecutor()
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert executor.seen == []
    assert outcome.text == "done"


# -- the bounds and the envelope rules the review of PR #52 asked for ---------


def _many_calls(count: int) -> str:
    calls = [(f"c{n}", "read_file", {"path": f"f{n}"}) for n in range(count)]
    return _calls(*calls)


def test_one_response_may_not_ask_for_unbounded_work() -> None:
    from chatgpt_use.application.agent_loop import MAX_CALLS_PER_RESPONSE

    channel = ScriptedChannel([_many_calls(MAX_CALLS_PER_RESPONSE + 1), "done"])
    executor = RecordingExecutor()
    with pytest.raises(AppError) as caught:
        asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert "the limit is 25" in caught.value.message
    assert executor.seen == [], "nothing from an over-large reply runs"


def test_the_whole_run_has_a_call_budget() -> None:
    """Many innocent replies must not add up to unlimited work."""
    from chatgpt_use.application.agent_loop import MAX_CALLS_PER_RUN

    per_reply = 5
    rounds = MAX_CALLS_PER_RUN // per_reply + 2
    executor = RecordingExecutor()
    # `max_steps` is high enough that only the call budget can stop this.
    ports = _ports(
        ScriptedChannel([_many_calls(per_reply)] * rounds), executor, max_steps=rounds + 5
    )
    with pytest.raises(AppError) as caught:
        asyncio.run(run_agent_loop("task", SPECS, ports))
    assert "the limit is 200" in caught.value.message
    assert len(executor.seen) <= MAX_CALLS_PER_RUN


def test_a_duplicate_call_id_rejects_the_envelope() -> None:
    duplicate = (
        '```json\n{"tool_calls":['
        '{"id":"same","name":"read_file","input":{"path":"a"}},'
        '{"id":"same","name":"read_file","input":{"path":"b"}}]}\n```'
    )
    channel = ScriptedChannel([duplicate, "done"])
    executor = RecordingExecutor()
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert executor.seen == []
    assert "duplicate call id" in channel.sent[1]
    assert outcome.text == "done"


def test_a_call_without_a_name_rejects_the_envelope() -> None:
    bad = '```json\n{"tool_calls":[{"id":"c1","input":{"path":"a"}}]}\n```'
    channel = ScriptedChannel([bad, "done"])
    executor = RecordingExecutor()
    asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert executor.seen == []
    assert "has no 'name'" in channel.sent[1]


def test_a_rejected_envelope_does_not_consume_a_step() -> None:
    """A bad block is re-emitted, not counted against `max_steps`."""
    bad = '```json\n{"tool_calls":[{"id":"c1","name":"read_file","input":"a"}]}\n```'
    good = _calls(("c2", "read_file", {"path": "b"}))
    channel = ScriptedChannel([bad, bad, bad, good, "done"])
    executor = RecordingExecutor()
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor, max_steps=1)))
    assert len(executor.seen) == 1, "the one good step still ran"
    assert outcome.text == "done"


def test_a_raising_tool_becomes_an_error_result() -> None:
    class _Boom:
        async def execute(self, name: str, arguments: dict[str, Any], call_id: str) -> ToolResult:
            raise RuntimeError("the disk caught fire")

    channel = ScriptedChannel([_calls(("c1", "read_file", {"path": "a"})), "done"])
    outcome = asyncio.run(
        run_agent_loop(
            "task",
            SPECS,
            AgentPorts(send=channel, execute=_Boom().execute, max_steps=4, say=lambda _l: None),
        )
    )
    assert "the disk caught fire" in channel.sent[1]
    assert outcome.text == "done"


def test_a_model_that_never_produces_valid_json_gives_up() -> None:
    """A rejected block costs no step, so it needs its own bound."""
    from chatgpt_use.application.agent_loop import MAX_INVALID_REPLIES

    bad = '```json\n{"tool_calls":[{"id":"c1","name":"read_file","input":"nope"}]}\n```'
    channel = ScriptedChannel([bad] * (MAX_INVALID_REPLIES + 5))
    with pytest.raises(AppError) as caught:
        asyncio.run(run_agent_loop("task", SPECS, _ports(channel, RecordingExecutor())))
    assert caught.value.kind is ErrorKind.unparseable
    assert str(MAX_INVALID_REPLIES) in caught.value.message
    assert len(channel.sent) <= MAX_INVALID_REPLIES + 2


def test_alternating_valid_and_invalid_replies_still_terminates() -> None:
    """A mix must not reset the invalid budget."""
    from chatgpt_use.application.agent_loop import MAX_INVALID_REPLIES

    bad = '```json\n{"tool_calls":[{"id":"c1","name":"read_file","input":"nope"}]}\n```'
    good = _calls(("c1", "read_file", {"path": "a"}))
    replies = []
    for _ in range(MAX_INVALID_REPLIES + 3):
        replies += [good, bad]
    replies.append("done")
    channel = ScriptedChannel(replies)
    with pytest.raises(AppError):
        asyncio.run(
            run_agent_loop("task", SPECS, _ports(channel, RecordingExecutor(), max_steps=50))
        )


def test_a_few_bad_replies_then_a_good_one_still_succeeds() -> None:
    bad = '```json\n{"tool_calls":[{"id":"c1","name":"read_file","input":"nope"}]}\n```'
    channel = ScriptedChannel([bad, bad, _calls(("c1", "read_file", {"path": "a"})), "done"])
    executor = RecordingExecutor()
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor)))
    assert outcome.text == "done"
    assert len(executor.seen) == 1
