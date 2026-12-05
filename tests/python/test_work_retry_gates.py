"""The gates that keep `work` from sending a task twice.

Issue #62: the connector runs the tools on the far side and sends back only
the model's text, so this side cannot tell whether a tool ran. A thin or
hedging report is therefore NOT a licence to send the task again — it is
reported as `incomplete`. These tests pin the gaps the earlier ones left:

- the `--loop` continuation is a continuation, not a second copy of the task;
- a task whose side effect may already have happened is not sent again;
- the user-facing documents do not promise exactly-once execution or
  tool-call telemetry;
- `--retries` still parses, and still changes nothing.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from chatgpt_use import cli
from chatgpt_use.application import workflows
from chatgpt_use.application.requests import ChannelOptions, CommandRequest, WorkRequest
from chatgpt_use.composition import Runtime
from chatgpt_use.domain.defaults import WORK_MAX_TURNS
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.models import CommandOutcome

ROOT = Path(__file__).resolve().parents[2]

#: A task text distinctive enough to find in a message. The continuation says
#: "Continue the TASK", so a one-letter task would match by accident.
TASK = "REFACTOR-THE-PARSER"


# -- fakes -------------------------------------------------------------------


@dataclass
class _Turn:
    """A turn that answers from a script and remembers what it was sent."""

    replies: list[str]
    sent: list[str] = field(default_factory=list)

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


@dataclass
class _Session:
    turn: Any

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError


@dataclass
class _Channel:
    session: _Session

    def hold(self) -> Any:
        channel = self

        class _Hold:
            async def __aenter__(self) -> _Session:
                return channel.session

            async def __aexit__(self, *_exc: object) -> None:
                return None

        return _Hold()


def _factory(channel: _Channel) -> Any:
    def build(options: ChannelOptions) -> _Channel:
        del options
        return channel

    return build


@dataclass
class _SideEffectTurn:
    """A turn that ran a tool on the far side and then hedged.

    The side effect is what makes the reply ambiguous: the work may already
    have happened, and this side cannot tell.
    """

    sent: list[str] = field(default_factory=list)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    reply: str = "I can do that, just point me at the file"

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        self.calls.append(("write_file", {"path": "a.txt", "content": "x"}))
        return self.reply


# -- (a) the loop continuation is not a task re-send --------------------------


def test_the_loop_continuation_is_not_a_task_re_send() -> None:
    """`--loop` continues a task; it does not send it a second time.

    The continuation is a new message that says "keep going", so the task text
    is absent from it — and the turn bound is the bound the caller asked for.
    """
    turn = _Turn(["did the first part\nSTATUS: CONTINUE"] * 10)
    asyncio.run(
        workflows.run_work(
            WorkRequest(task=TASK, loop=True, max_turns=2),
            channel_factory=_factory(_Channel(_Session(turn))),
            say=lambda _line: None,
        )
    )
    assert len(turn.sent) == 2, "the turn bound was not honoured"
    assert TASK in turn.sent[0], "the task was never sent"
    assert TASK not in turn.sent[1], "the continuation repeated the task"
    assert "Continue the TASK" in turn.sent[1]


def test_the_loop_never_resets_its_turn_budget() -> None:
    """Each turn counts once against `--max-turns`, so the loop ends there."""
    turn = _Turn(["still going\nSTATUS: CONTINUE"] * 20)
    asyncio.run(
        workflows.run_work(
            WorkRequest(task=TASK, loop=True, max_turns=4),
            channel_factory=_factory(_Channel(_Session(turn))),
            say=lambda _line: None,
        )
    )
    assert len(turn.sent) == 4
    # One task, three continuations.
    assert sum(1 for message in turn.sent if TASK in message) == 1


# -- (b) an ambiguous execution is never re-sent -----------------------------


def test_a_simulated_ambiguous_execution_is_never_re_sent() -> None:
    """The side effect may already have happened, so the task goes once.

    The turn below did call a tool — it records the call — and then answered
    with a hedged report. Nothing here can see that record, which is the
    whole point: the reply looks thin, the work may be done, so the run
    reports `incomplete` and does not send the task again.
    """
    turn = _SideEffectTurn()
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task=TASK),
            channel_factory=_factory(_Channel(_Session(turn))),
            say=lambda _line: None,
        )
    )
    assert turn.calls, "the fake did not execute a side effect"
    assert len(turn.sent) == 1, "the task was sent again after a possible execution"
    assert outcome.status is RequestStatus.incomplete


# -- (c) the documents promise nothing the code does not do -------------------

#: Phrases that would be a claim the code does not back: exactly-once
#: execution, guaranteed tool-call telemetry, or a thin report being sent
#: again.
#:
#: The list names the CLAIM forms only. The deprecated `--retries` help in
#: `contract.json` and in `CLI.md` describes the removed behaviour in the
#: past tense ("It used to re-nudge ..."), which is a statement of history
#: rather than a promise, and those documents are not ours to change here.
FORBIDDEN_CLAIMS = (
    "exactly once",
    "exactly-once",
    "never re-send",
    "is re-sent",
    "re-nudges",
    "re-nudge if",
    "guarantees that the tools",
)


def _contract_work_section() -> str:
    """The `work` part of the contract, as text.

    Only the `work` section: elsewhere in the contract "exactly once" is a
    legitimate phrase about a file edit, and it says nothing about `work`.
    """
    contract = json.loads(
        (ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8")
    )
    command = next(entry for entry in contract["cli"]["commands"] if entry["name"] == "work")
    return json.dumps(
        {
            "about": command["about"],
            "args": command["args"],
            "output": contract["output"]["commands"]["work"],
        },
        ensure_ascii=False,
    )


def test_the_documentation_makes_no_exactly_once_or_telemetry_promise() -> None:
    """Nothing user-facing may promise what `work` cannot deliver.

    `work` cannot promise exactly-once execution (the connector decides what
    runs), cannot promise tool-call telemetry (there is no request-correlated
    record — #62), and must not say a thin report is sent again.
    """
    documents = {
        "README.md": (ROOT / "README.md").read_text(encoding="utf-8"),
        "docs/contract/CLI.md": (ROOT / "docs" / "contract" / "CLI.md").read_text(encoding="utf-8"),
        "docs/contract/contract.json (work section)": _contract_work_section(),
    }
    for name, text in documents.items():
        lowered = text.lower()
        for claim in FORBIDDEN_CLAIMS:
            assert claim not in lowered, f"{name} claims {claim!r}"


# -- (d) --retries parses and changes nothing --------------------------------


def _run_work_cli(monkeypatch: pytest.MonkeyPatch, *args: str) -> CommandRequest:
    """Run `chatgpt-use work ...` and return the request it built."""
    captured: list[CommandRequest] = []

    async def record(request: CommandRequest) -> CommandOutcome:
        captured.append(request)
        return CommandOutcome(status=RequestStatus.completed)

    runtime = Runtime(execute=record)
    monkeypatch.setattr(cli, "build_runtime", lambda: runtime)
    result = CliRunner().invoke(cli.app, ["work", *args])
    assert result.exit_code == 0, result.output
    assert len(captured) == 1
    return captured[0]


def test_the_retries_flag_is_accepted_and_changes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--retries` still parses, and the request carries no retry count.

    The flag is deprecated and ignored (review P2.1): an accepted-but-inert
    flag is only honest if the API cannot carry it, so the request has no
    retry field, the turn bound is the default one, and the task is sent once.
    """
    request = _run_work_cli(monkeypatch, "Ship it", "--retries", "3")
    assert isinstance(request, WorkRequest)
    assert not hasattr(request, "retries"), "the request carries a retry count"
    assert request.max_turns == WORK_MAX_TURNS, "the turn bound was changed"

    turn = _SideEffectTurn(reply="thin, hedging report")
    outcome = asyncio.run(
        workflows.run_work(
            request,
            channel_factory=_factory(_Channel(_Session(turn))),
            say=lambda _line: None,
        )
    )
    assert len(turn.sent) == 1, "the task was sent again"
    assert outcome.status is RequestStatus.incomplete
