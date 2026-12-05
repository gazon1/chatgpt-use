"""What a completed review has to rest on (review P1.3).

The evidence used to be the NAME of a tool call: a diff cut at the cap and the
whole diff were both `git_diff`, and a `read_file` of a file with nothing to
do with the change was as good as a read of the changed file itself. So the
evidence is now what the call DID — a COMPLETE diff, and a look at the changed
code.

Offline: a fake channel answers from a script, a fake executor answers with
the outcome the test decides, and the executor's own metadata is checked
against a real workspace.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

from chatgpt_use.application.agent_loop import (
    AgentPorts,
    review_evidence,
    run_agent_loop,
)
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.packets import ToolOutcome, ToolResult

SPECS = [
    {"name": "read_file", "description": "read", "input_schema": {"type": "object"}},
    {"name": "git_diff", "description": "diff", "input_schema": {"type": "object"}},
    {"name": "grep", "description": "grep", "input_schema": {"type": "object"}},
]

CHANGED = ("src/app.py",)


def _calls(*calls: tuple[str, str, dict[str, Any]]) -> str:
    """A fenced tool-call block, the way the model writes it."""
    body = {"tool_calls": [{"id": i, "name": n, "input": a} for i, n, a in calls]}
    return "```json\n" + json.dumps(body) + "\n```"


class _Channel:
    """A channel that answers each send from a script."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.sent: list[str] = []

    async def __call__(self, message: str) -> str:
        self.sent.append(message)
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


class _Executor:
    """Answers each call with the outcome the test scripted."""

    def __init__(self, answers: dict[str, ToolOutcome]) -> None:
        self.answers = answers
        self.seen: list[str] = []

    async def execute(self, name: str, arguments: dict[str, Any], call_id: str) -> ToolResult:
        self.seen.append(name)
        answer = self.answers.get(name)
        assert answer is not None, f"the test did not script a call to {name}"
        return answer.model_copy(update={"id": call_id})


def _diff(*, complete: bool = True) -> ToolOutcome:
    return ToolOutcome(
        id="d",
        ok=True,
        content="the diff",
        operation="diff",
        complete=complete,
        partial_reason="" if complete else "the output stopped at 20000 characters",
    )


def _read(path: str) -> ToolOutcome:
    return ToolOutcome(id="r", ok=True, content="the file", operation="read", paths=(path,))


def _grep(path: str) -> ToolOutcome:
    return ToolOutcome(id="g", ok=True, content="the match", operation="grep", paths=(path,))


def _ports(channel: _Channel, executor: _Executor, evidence: Any) -> AgentPorts:
    return AgentPorts(
        send=channel,
        execute=executor.execute,
        max_steps=4,
        say=lambda _line: None,
        evidence=evidence,
    )


def test_a_diff_cut_at_the_cap_is_not_the_evidence() -> None:
    """A prefix of the diff is not the diff: the review would be of part of it."""
    channel = _Channel(
        [
            _calls(("c1", "git_diff", {})),
            _calls(("c2", "read_file", {"path": CHANGED[0]})),
            "the findings",
        ]
    )
    executor = _Executor({"git_diff": _diff(complete=False), "read_file": _read(CHANGED[0])})
    outcome = asyncio.run(
        run_agent_loop("task", SPECS, _ports(channel, executor, review_evidence(CHANGED)))
    )
    assert outcome.status is RequestStatus.incomplete
    assert outcome.error is not None and "diff" in outcome.error.message


def test_reading_a_file_outside_the_change_is_not_the_evidence() -> None:
    """A file with nothing to do with the change says nothing about it."""
    channel = _Channel(
        [
            _calls(("c1", "git_diff", {})),
            _calls(("c2", "read_file", {"path": "README.md"})),
            "the findings",
        ]
    )
    executor = _Executor({"git_diff": _diff(), "read_file": _read("README.md")})
    outcome = asyncio.run(
        run_agent_loop("task", SPECS, _ports(channel, executor, review_evidence(CHANGED)))
    )
    assert outcome.status is RequestStatus.incomplete
    assert outcome.error is not None and "src/app.py" in outcome.error.message


def test_reading_the_changed_code_after_a_whole_diff_completes() -> None:
    """The evidence is there, so the answer may be completed."""
    channel = _Channel(
        [
            _calls(("c1", "git_diff", {})),
            _calls(("c2", "read_file", {"path": CHANGED[0]})),
            "the findings",
        ]
    )
    executor = _Executor({"git_diff": _diff(), "read_file": _read(CHANGED[0])})
    outcome = asyncio.run(
        run_agent_loop("task", SPECS, _ports(channel, executor, review_evidence(CHANGED)))
    )
    assert outcome.status is RequestStatus.completed
    assert outcome.text == "the findings"


def test_a_search_of_the_changed_file_is_evidence_too() -> None:
    """The code behind the change may be FOUND rather than read whole."""
    channel = _Channel(
        [
            _calls(("c1", "git_diff", {})),
            _calls(("c2", "grep", {"pattern": "def run", "path": CHANGED[0]})),
            "the findings",
        ]
    )
    executor = _Executor({"git_diff": _diff(), "grep": _grep(CHANGED[0])})
    outcome = asyncio.run(
        run_agent_loop("task", SPECS, _ports(channel, executor, review_evidence(CHANGED)))
    )
    assert outcome.status is RequestStatus.completed


def test_two_reviews_do_not_share_their_evidence() -> None:
    """The evidence is local to the run: one review's work is not another's."""
    evidence = review_evidence(CHANGED)
    whole = _Channel(
        [
            _calls(("c1", "git_diff", {})),
            _calls(("c2", "read_file", {"path": CHANGED[0]})),
            "the findings",
        ]
    )
    thin = _Channel([_calls(("c1", "git_diff", {})), "the findings"])

    async def both() -> tuple[Any, Any]:
        return await asyncio.gather(
            run_agent_loop(
                "task",
                SPECS,
                _ports(
                    whole,
                    _Executor({"git_diff": _diff(), "read_file": _read(CHANGED[0])}),
                    evidence,
                ),
            ),
            run_agent_loop("task", SPECS, _ports(thin, _Executor({"git_diff": _diff()}), evidence)),
        )

    first, second = asyncio.run(both())
    assert first.status is RequestStatus.completed
    assert second.status is RequestStatus.incomplete


# -- the executor's own facts ------------------------------------------------


def test_a_read_names_the_file_it_read(tmp_path: Path) -> None:
    """The paths are relative to the workspace: that is how the change names them."""
    from chatgpt_use.adapters.tools.executor import ToolExecutor

    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    read = ToolExecutor(cwd=tmp_path).execute("read_file", {"path": "a.txt"})
    assert read.operation == "read"
    assert read.paths == ("a.txt",)
    assert read.complete is True


def test_a_match_names_the_file_it_came_from() -> None:
    """A path may contain a colon: the line number is what anchors the split."""
    from chatgpt_use.adapters.tools.executor import _match_path

    assert _match_path("a.txt:2: beta") == "a.txt"
    assert _match_path("we:ird/a.txt:2: beta") == "we:ird/a.txt"
    assert _match_path("no line number here") is None


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_a_diff_over_the_cap_says_it_was_a_prefix(tmp_path: Path) -> None:
    """The fact the evidence is built on: this diff is not the whole change."""
    from chatgpt_use.adapters.tools.executor import ToolExecutor

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "big.txt").write_text("x\n" * 20_000, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-qm", "one")
    executor = ToolExecutor(cwd=repo)

    small = executor.execute("git_diff", {})
    assert small.operation == "diff"
    assert small.complete is True

    (repo / "big.txt").write_text("y\n" * 20_000, encoding="utf-8")
    big = executor.execute("git_diff", {})
    assert big.operation == "diff"
    assert big.complete is False
    assert big.partial_reason
