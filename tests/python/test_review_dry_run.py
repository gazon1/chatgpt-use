"""A dry run of the review: the exact first message, and nothing else (issue #72).

The dry run builds what a real review would send, from the same functions the
real review uses, and prints it. It never opens a browser, never sends a
message and never runs a tool.
"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from chatgpt_use import cli
from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.requests import ReviewRequest
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.composition import Runtime
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.models import CommandOutcome
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths

FENCE = chr(96) * 3


def _calls(name: str, **arguments: Any) -> str:
    body = {"tool_calls": [{"id": "c1", "name": name, "input": arguments}]}
    return FENCE + "json\n" + json.dumps(body) + "\n" + FENCE


class FakeTurn:
    def __init__(self, replies: list[str]) -> None:
        self.replies = list(replies)
        self.sent: list[str] = []

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


class FakeSession:
    def __init__(self, turn: FakeTurn) -> None:
        self.turn = turn

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError


class FakeChannel:
    def __init__(self, session: FakeSession) -> None:
        self.session = session

    def hold(self) -> Any:
        channel = self

        class _Hold:
            async def __aenter__(self) -> FakeSession:
                return channel.session

            async def __aexit__(self, *_exc: object) -> None:
                return None

        return _Hold()


_OPERATIONS = {"read_file": "read", "git_diff": "diff"}


class RecordingExecutor:
    def close(self) -> bool:
        """The fake owns nothing, so closing it always succeeds."""
        return True

    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> Any:
        path = arguments.get("path") if name == "read_file" else None
        from chatgpt_use.domain.packets import ToolOutcome

        return ToolOutcome(
            id=call_id,
            ok=True,
            content="ok",
            operation=_OPERATIONS.get(name, ""),
            complete=True,
            paths=(path,) if isinstance(path, str) else (),
        )


SPECS = [
    {"name": "read_file", "description": "read", "input_schema": {"type": "object"}},
    {"name": "git_diff", "description": "diff", "input_schema": {"type": "object"}},
]

REVIEW_REPLIES = [_calls("git_diff"), _calls("read_file", path="a.txt"), "the review"]


class _NoUpgrade:
    def current_version(self) -> str:
        raise AssertionError("upgrade is not used by review")

    def latest_version(self) -> str:
        raise AssertionError("upgrade is not used by review")

    def skill_installs(self) -> list:
        raise AssertionError("upgrade is not used by review")

    def install(self, latest: str) -> tuple[bool, str]:
        raise AssertionError("upgrade is not used by review")

    def refresh(self, skill: object) -> tuple[bool, str]:
        raise AssertionError("upgrade is not used by review")


def _ports() -> Any:
    from chatgpt_use.application.use_cases import AgentWorkflowPorts, Ports

    return Ports(
        upgrade=_NoUpgrade(),  # ty: ignore[invalid-argument-type]
        agent=AgentWorkflowPorts(
            tool_specs=lambda profile: SPECS,
            tool_executor=lambda **_kw: RecordingExecutor(),
            workspace=worktree.GitWorktree(),
        ),
    )


@pytest.fixture
def repo(tmp_path: Path, git: Any) -> Path:
    """A real repository with one commit and one uncommitted change."""
    git("init", "-q", "-b", "main", cwd=tmp_path)
    git("config", "user.email", "t@example.com", cwd=tmp_path)
    git("config", "user.name", "T", cwd=tmp_path)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", ".", cwd=tmp_path)
    git("commit", "-qm", "first", cwd=tmp_path)
    git("checkout", "-q", "-b", "feature", cwd=tmp_path)
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    return tmp_path


# -- the payload -------------------------------------------------------------


def _dry_run(request: ReviewRequest) -> CommandOutcome:
    return asyncio.run(
        workflows.run_review(
            request,
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: pytest.fail("no tool may run"),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )


def test_the_dry_run_payload_is_the_first_message_of_a_real_review(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The parity the issue asks for: the same bytes, from the same source.

    The expected text is NOT written out here: it is the first argument the
    real workflow's fake Send received.
    """
    monkeypatch.chdir(repo)
    turn = FakeTurn(REVIEW_REPLIES)
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=lambda _options: FakeChannel(FakeSession(turn)),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed, outcome.error
    dry = _dry_run(ReviewRequest(base="main", dry_run=True))
    assert dry.status is RequestStatus.completed
    assert dry.text == turn.sent[0]


def test_the_dry_run_never_opens_a_channel_or_runs_a_tool(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    outcome = _dry_run(ReviewRequest(base="main", dry_run=True))
    assert outcome.status is RequestStatus.completed


def _workspace_of(lines: list[str]) -> Path:
    """The worktree the run named in its diagnostics."""
    for line in lines:
        if ") in " in line:
            return Path(line.split(") in ", 1)[1].strip())
    raise AssertionError("the workspace was never named")


def test_the_dry_run_removes_its_workspace(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The throwaway worktree is removed even though nothing was sent."""
    monkeypatch.chdir(repo)
    said: list[str] = []
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", dry_run=True),
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=said.append,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert not _workspace_of(said).exists()


def test_a_dry_run_that_fails_removes_its_workspace(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview that breaks leaves nothing behind."""
    monkeypatch.chdir(repo)
    said: list[str] = []

    def boom(profile: str) -> list[dict[str, Any]]:
        raise RuntimeError("the catalog is gone")

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", dry_run=True),
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=boom,
            workspace=worktree.GitWorktree(),
            say=said.append,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert not _workspace_of(said).exists()


def test_a_dry_run_that_cannot_remove_its_workspace_says_so(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worktree that stays on the disk is a failure of the run, not a clean one.

    The payload of the preview is still the payload -- the diagnostic goes
    to stderr, and stdout stays byte for byte what it was -- but the run is
    reported as failed: automation must not read a clean preview over a
    directory that is still on the disk.
    """
    monkeypatch.chdir(repo)
    said: list[str] = []

    class BusyWorkspace:
        """A worktree that cannot be removed."""

        def __init__(self) -> None:
            self.inner = worktree.GitWorktree()

        def prepare(self, cwd: Path, base: str, *, cancelled: threading.Event | None = None) -> Any:
            return self.inner.prepare(cwd, base, cancelled=cancelled)

        def cleanup(self, workspace: Any) -> None:
            raise RuntimeError("the worktree is busy")

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", dry_run=True),
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=BusyWorkspace(),
            say=said.append,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.text, "the payload of the preview is still the payload"
    assert outcome.exit_code != 0, "a failed run does not exit zero"
    assert outcome.error is not None
    assert "could not remove the review worktree" in outcome.error.message
    assert any("could not remove the review worktree" in line for line in said), said


def test_the_dry_run_keeps_the_workspace_with_keep(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    kept: list[str] = []
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", dry_run=True, keep=True),
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=kept.append,
        )
    )
    assert outcome.status is RequestStatus.completed
    line = next(line for line in kept if "kept the review worktree" in line)
    assert Path(line.split(" at ", 1)[1].strip()).exists()
    worktree.cleanup_workspace(
        worktree.ReviewWorkspace(
            dir=Path(line.split(" at ", 1)[1].strip()), merge_base="", changed_files=0
        )
    )


def test_the_dry_run_leaves_the_working_tree_alone(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    _dry_run(ReviewRequest(base="main", dry_run=True))
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"


def test_a_dry_run_with_a_chat_title_changes_nothing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview keeps its promise: nothing is opened and nothing is renamed."""
    monkeypatch.chdir(repo)
    said: list[str] = []
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", dry_run=True, chat_title="#3373"),
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: pytest.fail("no tool may run"),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=said.append,
        )
    )
    assert outcome.status is RequestStatus.completed, outcome.error
    assert not _workspace_of(said).exists()


def test_a_dry_run_never_touches_a_named_conversation(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview persists nothing: no conversation is created or reused."""
    monkeypatch.chdir(repo)
    store = ConversationStore(Paths(home=tmp_path / "home"))
    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", dry_run=True, conversation="pr-3373"),
            channel=lambda *_a, **_k: pytest.fail("no channel may be built"),
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert list((tmp_path / "home" / "conversations").glob("*.json")) == []


# -- the command -------------------------------------------------------------


def test_the_command_prints_only_the_payload_on_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """stdout is the payload, byte for byte: no heading, no trailing newline."""
    payload = "the exact first message\nwith a second line"

    async def record(request: Any) -> CommandOutcome:
        return CommandOutcome(status=RequestStatus.completed, text=payload)

    monkeypatch.setattr(cli, "build_runtime", lambda: Runtime(execute=record))
    result = CliRunner().invoke(cli.app, ["review", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert result.stdout == payload
    assert result.stderr == ""


def test_the_dry_run_flag_reaches_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[Any] = []

    async def record(request: Any) -> CommandOutcome:
        captured.append(request)
        return CommandOutcome(status=RequestStatus.completed)

    monkeypatch.setattr(cli, "build_runtime", lambda: Runtime(execute=record))
    result = CliRunner().invoke(cli.app, ["review", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert captured[0].dry_run is True
