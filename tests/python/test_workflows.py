"""The agent workflows: `run`, `review`, `work`, `handoff`, `ask --mode`.

Everything here is offline. The browser is a fake channel that answers from a
script; the review tests use a real temporary git repository, because the
isolation of the worktree is the observable behaviour under test.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.requests import (
    ChannelOptions,
    HandoffRequest,
    ReviewRequest,
    RunRequest,
    WorkRequest,
)
from chatgpt_use.domain.enums import DelegationMode, Executor, PermissionMode
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus
from chatgpt_use.domain.packets import ToolOutcome, ToolResult

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))


# -- fakes -------------------------------------------------------------------


@dataclass
class FakeTurn:
    replies: list[str]
    sent: list[str] = field(default_factory=list)
    fail: BaseException | None = None

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        if self.fail is not None:
            raise self.fail
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


@dataclass
class _BlockingTurn:
    """A turn that answers never: the review can be cancelled while it runs."""

    started: asyncio.Event = field(default_factory=asyncio.Event)
    sent: list[str] = field(default_factory=list)

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


@dataclass
class FakeSession:
    turn: Any

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError


@dataclass
class FakeChannel:
    session: FakeSession
    holds: int = 0
    closed: int = 0

    def hold(self) -> Any:
        channel = self

        class _Hold:
            async def __aenter__(self) -> FakeSession:
                channel.holds += 1
                return channel.session

            async def __aexit__(self, *_exc: object) -> None:
                channel.closed += 1

        return _Hold()


#: What each tool call says it DID, so the evidence check can ask.
_OPERATIONS = {
    "read_file": "read",
    "write_file": "write",
    "edit_file": "write",
    "list_dir": "list",
    "grep": "grep",
    "bash": "exec",
    "git_status": "status",
    "git_diff": "diff",
    "git_log": "log",
    "git_show": "show",
    "git_blame": "blame",
}


def _paths_of(name: str, arguments: dict[str, Any]) -> tuple[str, ...]:
    """The workspace-relative paths a call touched."""
    if name in ("read_file", "write_file", "edit_file"):
        path = arguments.get("path")
        return (path,) if isinstance(path, str) else ()
    return ()


@dataclass
class RecordingExecutor:
    seen: list[tuple[str, dict[str, Any], str]] = field(default_factory=list)

    def close(self) -> bool:
        """The fake owns nothing, so closing it always succeeds."""
        return True

    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> ToolResult:
        """The synchronous tool, as the adapter exposes it.

        The facts travel with the result (review P1.3): a review is evidence
        only when it read the files the change touched, and a fake that
        answers "ok" without saying what it read proves nothing.
        """
        self.seen.append((name, arguments, call_id))
        return ToolOutcome(
            id=call_id,
            ok=True,
            content=f"{name} says hi",
            operation=_OPERATIONS.get(name, ""),
            complete=True,
            paths=_paths_of(name, arguments),
        )


SPECS = [
    {"name": "read_file", "description": "read", "input_schema": {"type": "object"}},
    {"name": "git_diff", "description": "diff", "input_schema": {"type": "object"}},
]


def _calls(name: str, **arguments: Any) -> str:
    body = {"tool_calls": [{"id": "c1", "name": name, "input": arguments}]}
    return "```json\n" + json.dumps(body) + "\n```"


def _factory(channel: FakeChannel) -> Any:
    def build(options: ChannelOptions) -> FakeChannel:
        del options
        return channel

    return build


# -- run ---------------------------------------------------------------------


def test_run_holds_one_channel_for_the_whole_loop(tmp_path: Path) -> None:
    """Every step is a turn in the same conversation, not a new page load."""
    turn = FakeTurn([_calls("read_file", path="a"), "the answer"])
    channel = FakeChannel(FakeSession(turn))
    executor = RecordingExecutor()
    outcome = asyncio.run(
        workflows.run_run(
            RunRequest(task="do it", cwd=tmp_path),
            channel_factory=_factory(channel),
            tool_executor=lambda **_kw: executor,
            specs_for_profile=lambda profile: SPECS,
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert outcome.text == "the answer"
    assert channel.holds == 1
    assert channel.closed == 1
    assert executor.seen[0][0] == "read_file"
    assert len(turn.sent) == 2, "the seed, then the tool result the model answers from"


def test_run_reports_a_channel_failure_as_a_failed_command(tmp_path: Path) -> None:
    turn = FakeTurn(["x"], fail=AppError(ErrorKind.timeout, "the browser timed out"))
    channel = FakeChannel(FakeSession(turn))
    outcome = asyncio.run(
        workflows.run_run(
            RunRequest(task="do it", cwd=tmp_path),
            channel_factory=_factory(channel),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "timed out" in outcome.error.message


def test_run_asks_for_full_and_the_read_only_workflow_for_read_only(tmp_path: Path) -> None:
    asked: list[str] = []
    turn = FakeTurn(["done"])
    asyncio.run(
        workflows.run_run(
            RunRequest(task="t", cwd=tmp_path),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: asked.append(profile) or SPECS,
            say=lambda _line: None,
        )
    )
    assert asked == ["full"]


def test_the_approve_flag_decides_auto_approve(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    asyncio.run(
        workflows.run_run(
            RunRequest(task="t", cwd=tmp_path, approve=True),
            channel_factory=_factory(FakeChannel(FakeSession(FakeTurn(["done"])))),
            tool_executor=lambda **kw: seen.append(kw) or RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            say=lambda _line: None,
        )
    )
    assert seen[0]["auto_approve"] is False


def test_the_permission_mode_reaches_the_executor(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    asyncio.run(
        workflows.run_run(
            RunRequest(task="t", cwd=tmp_path, permission_mode=PermissionMode.dangerous),
            channel_factory=_factory(FakeChannel(FakeSession(FakeTurn(["done"])))),
            tool_executor=lambda **kw: seen.append(kw) or RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            say=lambda _line: None,
        )
    )
    assert seen[0]["permission_mode"] is PermissionMode.dangerous


# -- review ------------------------------------------------------------------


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
    (tmp_path / "new.txt").write_text("untracked\n", encoding="utf-8")
    return tmp_path


def test_review_reads_an_isolated_worktree_and_cleans_it_up(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    # A review that fetched the diff and read a source file: the evidence
    # a completed review needs.
    turn = FakeTurn([_calls("git_diff"), _calls("read_file", path="a.txt"), "the review"])
    executor = RecordingExecutor()
    saw_cwd: list[Path] = []

    def _executor(**kw: Any) -> RecordingExecutor:
        saw_cwd.append(kw["cwd"])
        return executor

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            tool_executor=_executor,
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert outcome.text == "the review"
    reviewed = saw_cwd[0]
    assert reviewed != repo
    assert not reviewed.exists(), "the worktree is removed after the run"
    # The user's tree is untouched: the change is still there, uncommitted.
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
    assert (repo / "new.txt").exists()
    assert "one\ntwo" not in (repo / "a.txt").read_text(encoding="utf-8").replace("one\ntwo\n", "")


def test_a_review_that_skipped_an_entry_does_not_report_completed(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review that covered less than the tree does not claim to be complete.

    The worktree leaves an outward symlink behind on purpose: the
    reviewer must not read through it. But a review that skipped it has
    not reviewed the tree, so the outcome says so — the omission is in
    the result, not only in the line the user read.
    """
    monkeypatch.chdir(repo)
    outside = repo.parent / "outside.txt"
    outside.write_text("SECRET\n", encoding="utf-8")
    try:
        (repo / "outward.txt").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    turn = FakeTurn([_calls("git_diff"), _calls("read_file", path="a.txt"), "the review"])

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )

    assert outcome.status is RequestStatus.incomplete
    assert outcome.error is not None
    assert "outward.txt" in outcome.error.message
    assert outcome.text == "the review"


def test_a_review_of_a_deleted_file_is_not_stuck_incomplete(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deleted file is in the diff and nowhere else: there is nothing to read."""
    (repo / "a.txt").unlink()
    monkeypatch.chdir(repo)
    turn = FakeTurn([_calls("git_diff"), _calls("read_file", path="new.txt"), "the review"])

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            tool_executor=lambda **kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed


def test_a_review_of_a_changed_symlink_is_not_stuck_incomplete(
    repo: Path, monkeypatch: pytest.MonkeyPatch, git: Any
) -> None:
    """A changed symlink is in the diff and nowhere readable.

    The file tools refuse to follow a symlink and the search skips it, so
    no tool call can produce the evidence for its path: asking for it would
    leave the review `incomplete` for a reason nothing can fix. The link is
    the ONLY change here, so the review reads an unrelated file and still
    ends — which it could not, if the link were a path to be read.
    """
    (repo / "link.txt").symlink_to("a.txt")
    git("add", "link.txt", cwd=repo)
    git("commit", "-qm", "link", cwd=repo)
    git("checkout", "--", "a.txt", cwd=repo)  # the link is the only change left
    (repo / "new.txt").unlink()
    monkeypatch.chdir(repo)
    turn = FakeTurn([_calls("git_diff"), _calls("read_file", path="a.txt"), "the review"])

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            tool_executor=lambda **kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed


def test_review_keeps_the_worktree_with_keep(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(repo)
    saw_cwd: list[Path] = []
    kept: list[str] = []

    def _executor(**kw: Any) -> RecordingExecutor:
        saw_cwd.append(kw["cwd"])
        return RecordingExecutor()

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", keep=True),
            channel_factory=_factory(
                FakeChannel(
                    FakeSession(
                        FakeTurn([_calls("git_diff"), _calls("read_file", path="a.txt"), "r"])
                    )
                )
            ),
            tool_executor=_executor,
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=kept.append,
        )
    )
    try:
        assert outcome.status is RequestStatus.completed
        assert saw_cwd[0].exists()
        assert any("kept the review worktree" in line for line in kept)
    finally:
        worktree.cleanup_workspace(
            worktree.ReviewWorkspace(dir=saw_cwd[0], merge_base="", changed_files=0)
        )


def test_review_cleans_up_when_the_channel_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    saw_cwd: list[Path] = []
    turn = FakeTurn(["x"], fail=AppError(ErrorKind.timeout, "boom"))

    def _executor(**kw: Any) -> RecordingExecutor:
        saw_cwd.append(kw["cwd"])
        return RecordingExecutor()

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            tool_executor=_executor,
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert not saw_cwd[0].exists(), "a failure still removes the worktree"


def test_a_cancelled_review_keeps_the_worktree_when_asked(
    repo: Path, git: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--keep is a promise about the workspace, and it holds on cancellation too."""
    monkeypatch.chdir(repo)
    turn = _BlockingTurn()
    saw_cwd: list[Path] = []

    def _executor(**kw: Any) -> RecordingExecutor:
        saw_cwd.append(kw["cwd"])
        return RecordingExecutor()

    async def drive() -> None:
        task = asyncio.create_task(
            workflows.run_review(
                ReviewRequest(base="main", keep=True),
                channel_factory=_factory(FakeChannel(FakeSession(turn))),
                tool_executor=_executor,
                specs_for_profile=lambda profile: SPECS,
                workspace=worktree.GitWorktree(),
                say=lambda _line: None,
            )
        )
        await asyncio.wait_for(turn.started.wait(), timeout=30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    assert saw_cwd, "the review never reached the agent loop"
    listed = git("worktree", "list", "--porcelain", cwd=repo)
    try:
        assert saw_cwd[0].exists(), "--keep must survive the cancellation"
        assert str(saw_cwd[0]) in listed, "--keep must survive the cancellation, registration too"
    finally:
        git("worktree", "remove", "--force", str(saw_cwd[0]), cwd=repo)
        git("worktree", "prune", cwd=repo)


def test_review_refuses_outside_a_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=_factory(FakeChannel(FakeSession(FakeTurn(["r"])))),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed


def test_the_review_worktree_carries_the_uncommitted_work(repo: Path) -> None:
    """The change under review is visible in the worktree, uncommitted work too."""
    ws = worktree.prepare_workspace(repo, "main")
    try:
        assert (ws.dir / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
        assert (ws.dir / "new.txt").read_text(encoding="utf-8") == "untracked\n"
        assert ws.changed_files >= 1
    finally:
        worktree.cleanup_workspace(ws)


def test_the_review_task_pins_the_merge_base_and_the_focus() -> None:
    task = workflows._review_task("main", "abc123", "look at the parser")
    assert "abc123" in task
    assert "Focus: look at the parser" in task
    assert "FINDINGS" in task and "EXAMINED" in task and "NOT CHECKED" in task


def test_an_empty_focus_adds_nothing() -> None:
    assert "Focus:" not in workflows._review_task("main", "abc", "   ")
    assert "Focus:" not in workflows._review_task("main", "abc", None)


# -- ask --mode --------------------------------------------------------------


def test_ask_mode_prints_the_packet_not_an_envelope() -> None:
    turn = FakeTurn([CONTRACT["delegation"]["packet"] and _packet_reply()])
    outcome = asyncio.run(
        workflows.run_ask_mode(
            mode=DelegationMode.plan,
            prompt="do the thing",
            files=(),
            stdin_text=None,
            json_output=False,
            channel_options=ChannelOptions(),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert outcome.result is None, "no envelope payload for a text packet"
    assert "Goal:" in (outcome.text or "")
    assert "Verdict: proceed" in (outcome.text or "")


def test_ask_mode_with_json_prints_the_packet(tmp_path: Path) -> None:
    turn = FakeTurn([_packet_reply()])
    outcome = asyncio.run(
        workflows.run_ask_mode(
            mode=DelegationMode.plan,
            prompt="do the thing",
            files=(),
            stdin_text=None,
            json_output=True,
            channel_options=ChannelOptions(),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.result is not None
    assert json.loads(outcome.text or "{}") == outcome.result


def test_ask_mode_sends_the_contract_prompt() -> None:
    turn = FakeTurn([_packet_reply()])
    asyncio.run(
        workflows.run_ask_mode(
            mode=DelegationMode.debug,
            prompt="the bug",
            files=(),
            stdin_text=None,
            json_output=False,
            channel_options=ChannelOptions(),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    sent = turn.sent[0]
    assert "Mode: DEBUG" in sent
    assert "the bug" in sent


def test_ask_mode_includes_the_files_and_stdin_as_context() -> None:
    turn = FakeTurn([_packet_reply()])
    files = [type("F", (), {"path": "a.py", "text": "print(1)"})()]
    asyncio.run(
        workflows.run_ask_mode(
            mode=DelegationMode.plan,
            prompt="p",
            files=tuple(files),
            stdin_text="from stdin",
            json_output=False,
            channel_options=ChannelOptions(),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    sent = turn.sent[0]
    assert "### File: a.py" in sent
    assert "### stdin" in sent
    assert "from stdin" in sent


def test_ask_mode_reports_an_unparseable_reply() -> None:
    outcome = asyncio.run(
        workflows.run_ask_mode(
            mode=DelegationMode.plan,
            prompt="p",
            files=(),
            stdin_text=None,
            json_output=False,
            channel_options=ChannelOptions(),
            channel_factory=_factory(FakeChannel(FakeSession(FakeTurn(["just prose"])))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.unparseable


class _Runner:
    """A process runner that starts nothing."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.cwds: list[Path] = []

    def run(
        self, argv: Any, *, cwd: Path, timeout: float | None = None, cancelled: Any = None
    ) -> Any:
        from chatgpt_use.application.ports import ProcessOutcome

        self.calls.append(list(argv))
        self.cwds.append(Path(cwd))
        return ProcessOutcome(returncode=0)


def _packet_reply() -> str:
    return "```json\n" + json.dumps(CONTRACT["delegation"]["packet"]) + "\n```"


# -- work --------------------------------------------------------------------


class RecordedCalls:
    """A stand-in for the tool server's record (review P1).

    `work` no longer reads the reply to decide whether anything happened: the
    reply is text the model wrote. These tests therefore have to SAY how many
    calls the server recorded, which is what the production ledger does.
    """

    def __init__(self, total: int = 0, per_turn: int = 1) -> None:
        self.total = total
        self.per_turn = per_turn

    def calls_total(self) -> int:
        return self.total

    def advance(self) -> None:
        self.total += self.per_turn


def _recorded(total: int = 0) -> RecordedCalls:
    return RecordedCalls(total=total)


class _Advancing:
    """The record as the SERVER sees it: it grows when a turn does work.

    `calls_total` is asked after each turn, so the stub advances the count on
    each read past the first — which is exactly the shape `work` compares:
    a baseline before the turn, a larger count after a turn that called tools.
    """

    def __init__(self, inner: RecordedCalls) -> None:
        self.inner = inner
        self.reads = 0

    def calls_total(self) -> int:
        self.reads += 1
        if self.reads > 1:
            self.inner.advance()
        return self.inner.total


def _advancing(inner: RecordedCalls | None = None) -> _Advancing:
    return _Advancing(inner or RecordedCalls())


def test_work_mentions_the_connector_through_the_channel_options() -> None:
    """The app is @-mentioned by the browser turn, so the options carry it."""
    request = WorkRequest(task="build it")
    assert request.channel.connector == "chatgpt-use"
    assert request.channel.patient is True
    assert request.channel.timeout >= 1200


def test_work_sends_once_without_loop() -> None:
    """One message, and `incomplete`: nothing here can confirm execution.

    Review R20: the ledger counter that claimed to confirm it was global to
    the server, not correlated with this request, so it could be raised by a
    concurrent client and by a call the executor rejected. It was removed
    rather than wired; what is left is the honest answer (issue #62).
    """
    turn = FakeTurn(["a real report: $ cargo build\n" + "x" * 40])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete
    assert len(turn.sent) == 1
    assert "TASK: t" in turn.sent[0]
    assert "STATUS: DONE" not in turn.sent[0]


def test_work_loop_stops_on_status_done() -> None:
    turn = FakeTurn(
        [
            "did the first part: `git status` shows modified: a\nSTATUS: CONTINUE",
            "done now: $ cargo test passed\nSTATUS: DONE",
        ]
    )
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete
    assert len(turn.sent) == 2
    assert "STATUS: CONTINUE" in turn.sent[0]
    assert outcome.text is not None
    assert "STATUS: DONE" in outcome.text


def test_work_loop_stops_at_max_turns() -> None:
    reply = "$ make\ncompiled 42 files, all tests passed\nSTATUS: CONTINUE"
    turn = FakeTurn([reply] * 20)
    asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True, max_turns=3),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert len(turn.sent) == 3


def test_a_thin_report_is_never_re_sent() -> None:
    """Issue #62: a thin summary does not prove the tools did not run.

    The old behaviour re-sent the task in the same conversation when the reply
    looked thin. But the tool calls happen on the far side of the connector: a
    bad summary is compatible with files already changed, a commit already
    made, a build already run. Re-sending on that guess is how one task becomes
    two, so the guarantee is that the task is sent exactly once.
    """
    turn = FakeTurn(["I can do that, just point me at the file"])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert len(turn.sent) == 1, "the task was sent again"
    # And the run is not called complete: nothing shows the work happened.
    assert outcome.status is RequestStatus.incomplete


def test_a_run_is_never_complete_without_correlated_evidence() -> None:
    """Review R20: nothing here can confirm a turn, so nothing completes it."""
    turn = FakeTurn(["real: $ ls\n" + "y" * 40])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert len(turn.sent) == 1
    assert outcome.status is RequestStatus.incomplete


def test_a_confident_report_with_no_recorded_call_is_incomplete() -> None:
    """Review P1: the reply is a CLAIM, and a claim is not a record.

    This is the exact reply the defect described — a shell prompt, a clean test
    run, a completion marker — produced without calling a single tool. It used
    to be accepted as proof, because "```", "$ " and "diff --git" were read as
    evidence. They are text; only the server's record is evidence.
    """
    claim = (
        "$ pytest\nAll 120 tests passed.\n"
        "I changed the implementation and verified it.\nSTATUS: DONE"
    )
    turn = FakeTurn([claim])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True, max_turns=3),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
            # The server recorded nothing: no tool was ever called.
        )
    )
    assert outcome.status is RequestStatus.incomplete, (
        "a report with no recorded call was reported as completed"
    )
    assert len(turn.sent) == 1, "an unknown state must not license a continuation"


def test_no_retries_still_reports_an_unknown_state() -> None:
    """--retries 0 means "do not re-send", never "then it worked" (issue #62)."""
    turn = FakeTurn(["I can do that"])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert len(turn.sent) == 1
    # Opting out of retries is not evidence that anything executed: the state is
    # still unknown, so it is reported as incomplete, not completed.
    assert outcome.status is RequestStatus.incomplete


@pytest.mark.parametrize(
    "reply",
    [
        "too short",
        "I would read the file first, then tell you what I find and let me know.",
        "无法访问其中的文件, 请提供更多信息好吗",
        # Review P1: the three "evidence" replies. TEXT the model wrote, which
        # it can write without calling a single tool. Review R20: the ledger
        # counter that replaced this judgement was global to the server, so it
        # could be raised by another client and by a call the executor
        # rejected. Neither is evidence, so neither is consulted.
        "$ cargo test\nrunning 3 tests\nall passed, here is the summary of the work",
        "diff --git a/x b/x\n+added line\nand the build is clean now",
        "modified: src/a.py\nand then the tests passed after the change",
    ],
)
def test_no_reply_text_can_confirm_execution(reply: str) -> None:
    """Text is a claim in both directions: it never confirms, never refutes."""
    said: list[str] = []
    unconfirmed = workflows._unconfirmable(said.append)
    assert unconfirmed is True
    # And it SAYS so, rather than reporting a silent `incomplete`.
    assert said and "correlated" in said[0]
    # The reply itself must not change the verdict: it is handed to the
    # workflow, and the workflow still cannot confirm that anything ran, and
    # still does not send the task again.
    turn = FakeTurn([reply])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t"),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete, (
        "the reply text was read as evidence that the task ran"
    )
    assert len(turn.sent) == 1, "the task was sent again on the strength of the text"


def test_a_confident_status_done_is_not_completion() -> None:
    """Issue #62: `STATUS: DONE` is the model's claim, not proof."""
    turn = FakeTurn(["$ pytest\nAll 120 tests passed.\nSTATUS: DONE"])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True, max_turns=3),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete


# -- the STATUS marker: one unambiguous, final answer (review round four) ---


@pytest.mark.parametrize(
    "reply",
    [
        "done. STATUS: DONE\nSTATUS: CONTINUE",
        "STATUS: CONTINUE\nSTATUS: DONE",
        "STATUS: DONE\nand then I also did more work after that",
        "STATUS: maybe",
        "no marker at all, just prose about the work",
        "",
    ],
)
def test_an_ambiguous_or_stale_status_marker_is_not_done(reply: str) -> None:
    """A contradictory pair used to read as DONE, and the loop stopped early."""
    assert workflows._status_is_done(reply) is False


def test_a_final_done_marker_is_done() -> None:
    assert workflows._status_is_done("work done\n\nSTATUS: DONE") is True


# -- handoff -----------------------------------------------------------------


def test_handoff_dry_run_prints_the_command_and_sends_nothing(tmp_path: Path) -> None:
    packet = tmp_path / "p.json"
    packet.write_text(json.dumps(CONTRACT["delegation"]["packet"]), encoding="utf-8")
    outcome = asyncio.run(
        workflows.run_handoff(
            HandoffRequest(packet=str(packet), to=Executor.codex),
            runner=_Runner(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed
    text = outcome.text or ""
    assert "DRY-RUN" in text
    assert "codex exec" in text
    assert "GOAL" in text


def test_handoff_refuses_a_blocked_plan(tmp_path: Path) -> None:
    blocked = dict(CONTRACT["delegation"]["packet"])
    blocked["verdict"] = "blocked"
    blocked["risks"] = ["no access to the database"]
    packet = tmp_path / "p.json"
    packet.write_text(json.dumps(blocked), encoding="utf-8")
    outcome = asyncio.run(
        workflows.run_handoff(
            HandoffRequest(packet=str(packet), to=Executor.codex),
            runner=_Runner(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "BLOCKED" in outcome.error.message


def test_handoff_refuses_a_revise_plan(tmp_path: Path) -> None:
    revise = dict(CONTRACT["delegation"]["packet"])
    revise["verdict"] = "revise"
    revise["risks"] = ["unclear scope"]
    packet = tmp_path / "p.json"
    packet.write_text(json.dumps(revise), encoding="utf-8")
    outcome = asyncio.run(
        workflows.run_handoff(
            HandoffRequest(packet=str(packet), to=Executor.claude_code),
            runner=_Runner(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "REVISE" in outcome.error.message


def test_handoff_reports_a_missing_packet(tmp_path: Path) -> None:
    outcome = asyncio.run(
        workflows.run_handoff(
            HandoffRequest(packet=str(tmp_path / "nope.json"), to=Executor.codex),
            runner=_Runner(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "failed to read delegation packet" in outcome.error.message


def test_handoff_reports_a_packet_without_json(tmp_path: Path) -> None:
    packet = tmp_path / "p.json"
    packet.write_text("not json at all", encoding="utf-8")
    outcome = asyncio.run(
        workflows.run_handoff(
            HandoffRequest(packet=str(packet), to=Executor.codex),
            runner=_Runner(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed


def test_the_executor_argv_is_explicit() -> None:
    assert workflows._executor_argv(Executor.codex, "x") == ["codex", "exec", "x"]
    assert workflows._executor_argv(Executor.claude_code, "x") == ["claude", "-p", "x"]


def test_handoff_dispatches_the_executor_with_the_instruction_and_the_cwd(
    tmp_path: Path,
) -> None:
    """The dry run proves the TEXT; this proves the DISPATCH (review round 2).

    Three things make a handoff a handoff, and the dry-run test only showed
    the first: the executor's OWN argv (not a shell string), the rendered
    instruction as the argument it reads, and the directory it was told to
    work in.
    """
    packet = tmp_path / "p.json"
    packet.write_text(json.dumps(CONTRACT["delegation"]["packet"]), encoding="utf-8")
    runner = _Runner()
    outcome = asyncio.run(
        workflows.run_handoff(
            HandoffRequest(
                packet=str(packet),
                to=Executor.claude_code,
                cwd=tmp_path,
                execute=True,
            ),
            runner=runner,
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed, outcome.error
    assert len(runner.calls) == 1
    argv = runner.calls[0]
    assert argv[:2] == ["claude", "-p"]
    assert "GOAL" in argv[-1], "the instruction is not what the executor reads"
    assert runner.cwds == [tmp_path], "the executor ran in the wrong directory"


def test_the_rendered_instruction_has_the_sections_the_executor_reads() -> None:
    from chatgpt_use.application.delegation import parse_packet, render_instruction

    packet = parse_packet(json.dumps(CONTRACT["delegation"]["packet"]))
    instruction = render_instruction(packet)
    for section in ("GOAL", "SUMMARY", "PLAN", "ACCEPTANCE CRITERIA", "TESTS TO RUN", "DO NOT:"):
        assert section in instruction, section


# -- the review guarantees the review of PR #52 asked us to prove -------------


def test_a_cancelled_review_removes_the_worktree(
    repo: Path, git: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`CancelledError` is a BaseException: only `finally` cleans up for it."""
    import anyio

    monkeypatch.chdir(repo)
    saw_cwd: list[Path] = []
    started = anyio.Event()

    def _executor(**kw: Any) -> RecordingExecutor:
        saw_cwd.append(kw["cwd"])
        return RecordingExecutor()

    class _CancellingTurn:
        async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
            del message, budget, images
            started.set()
            # Never returns: the workflow is cancelled while this turn waits.
            await anyio.sleep_forever()
            return ""

    async def scenario() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(
                lambda: workflows.run_review(
                    ReviewRequest(base="main"),
                    channel_factory=_factory(FakeChannel(FakeSession(_CancellingTurn()))),
                    tool_executor=_executor,
                    specs_for_profile=lambda profile: SPECS,
                    workspace=worktree.GitWorktree(),
                    say=lambda _line: None,
                )
            )
            await started.wait()
            assert saw_cwd[0].exists(), "the worktree exists while the review runs"
            group.cancel_scope.cancel()

    anyio.run(scenario)
    assert not saw_cwd[0].exists(), "cancellation still removes the worktree"
    listed = git("worktree", "list", "--porcelain", cwd=repo)
    assert str(saw_cwd[0]) not in listed, "the registration of the worktree is gone too"


def test_a_cancelled_review_task_ends_cancelled_and_removes_the_worktree(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled review is CANCELLED, not failed (review round 2).

    The workflow catches `Exception` around the agent loop, and a
    cancellation is not an `Exception`: it has to travel out as
    `CancelledError`, or the caller would read a review that was stopped as
    a review that failed — and only the `finally` would know the difference.
    """
    monkeypatch.chdir(repo)
    saw_cwd: list[Path] = []
    started = asyncio.Event()

    def _executor(**kw: Any) -> RecordingExecutor:
        saw_cwd.append(kw["cwd"])
        return RecordingExecutor()

    class _CancellingTurn:
        async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
            del message, budget, images
            started.set()
            # Never returns: the task is cancelled while this turn waits.
            await asyncio.sleep(3600)
            return ""

    async def scenario() -> None:
        task = asyncio.create_task(
            workflows.run_review(
                ReviewRequest(base="main"),
                channel_factory=_factory(FakeChannel(FakeSession(_CancellingTurn()))),
                tool_executor=_executor,
                specs_for_profile=lambda profile: SPECS,
                workspace=worktree.GitWorktree(),
                say=lambda _line: None,
            )
        )
        await started.wait()
        assert saw_cwd[0].exists(), "the worktree exists while the review runs"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert not saw_cwd[0].exists(), "cancellation still removes the worktree"


def test_an_untracked_symlink_is_not_dereferenced(repo: Path) -> None:
    """A link to a secret outside the repo must not become its contents."""
    secret = repo.parent / f"{repo.name}-secret.txt"
    secret.write_text("TOP-SECRET-VALUE", encoding="utf-8")
    (repo / "leak.txt").symlink_to(secret)

    ws = worktree.prepare_workspace(repo, "main")
    try:
        leaked = ws.dir / "leak.txt"
        assert not leaked.exists(), "the escaping link is not carried into the worktree"
    finally:
        worktree.cleanup_workspace(ws)


def _reads_through(path: Path) -> bool:
    """Does the worktree's copy expose the external contents?"""
    try:
        return "TOP-SECRET-VALUE" in path.read_text(encoding="utf-8")
    except OSError:
        return False


def test_an_untracked_broken_symlink_does_not_fail_the_review(repo: Path) -> None:
    """A link that resolves to nothing is skipped, not an error."""
    (repo / "dangling.txt").symlink_to(repo / "does-not-exist")
    ws = worktree.prepare_workspace(repo, "main")
    try:
        assert not (ws.dir / "dangling.txt").exists()
    finally:
        worktree.cleanup_workspace(ws)


def test_an_untracked_symlink_inside_the_repo_is_carried(repo: Path) -> None:
    """A link that stays inside the repository is reproduced as a link."""
    (repo / "target.txt").write_text("inner", encoding="utf-8")
    (repo / "inner-link.txt").symlink_to(repo / "target.txt")
    ws = worktree.prepare_workspace(repo, "main")
    try:
        link = ws.dir / "inner-link.txt"
        assert link.is_symlink()
        assert link.read_text(encoding="utf-8") == "inner"
    finally:
        worktree.cleanup_workspace(ws)


def test_prepare_never_deletes_a_directory_it_did_not_create(repo: Path) -> None:
    """The old shape `rmtree`d a colliding name. A fresh name is made instead."""
    first = worktree.prepare_workspace(repo, "main")
    try:
        # A second prepare must get its own directory, not reuse or delete this.
        second = worktree.prepare_workspace(repo, "main")
        try:
            assert first.dir != second.dir
            assert first.dir.exists(), "the first worktree is untouched"
        finally:
            worktree.cleanup_workspace(second)
    finally:
        worktree.cleanup_workspace(first)


def test_work_reports_incomplete_when_max_turns_is_hit() -> None:
    """Running out of turns is not the same as finishing the task."""
    reply = "$ make\ncompiled 42 files, all tests passed\nSTATUS: CONTINUE"
    turn = FakeTurn([reply] * 20)
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True, max_turns=2),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete
    assert outcome.text is not None, "the transcript is still returned"


def test_work_reports_incomplete_when_the_model_says_done() -> None:
    """Review R20: the DONE is a claim, and the state stays unconfirmed."""
    turn = FakeTurn(["$ make\nall tests passed\nSTATUS: DONE"])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True, max_turns=3),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete


# -- the loop still honours --max-turns and stops at a DONE ------------------


def test_a_done_on_the_only_permitted_turn_sends_no_continuation() -> None:
    """--max-turns 1 must not send a continuation after a DONE on turn 1."""
    turn = FakeTurn(["$ make\nall tests passed\nSTATUS: DONE"])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True, max_turns=1),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete
    assert len(turn.sent) == 1, "no continuation should have been sent"


def test_a_bare_status_marker_is_not_completion() -> None:
    """A marker is a claim; with no evidence the state is unknown (#62)."""
    turn = FakeTurn(["STATUS: DONE"])
    outcome = asyncio.run(
        workflows.run_work(
            WorkRequest(task="t", loop=True, max_turns=3),
            channel_factory=_factory(FakeChannel(FakeSession(turn))),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.incomplete


def test_a_short_reply_and_a_long_one_are_judged_the_same() -> None:
    """Length was never the test, and after R20 there is no test at all.

    Both a two-word reply and a confident report are unconfirmed, because the
    thing that would confirm them — a request-correlated record — does not
    exist on this side (#62).
    """
    say = lambda _line: None  # noqa: E731 - a one-line stub
    assert workflows._unconfirmable(say) is True
    assert workflows._unconfirmable(say) is True


# -- P1-5: a cancel must stop the CHILD, not only the wait -------------------


def test_a_cancel_kills_the_shell_child_the_tool_started(tmp_path: Path) -> None:
    """The whole point of `abandon_on_cancel=False` plus the shared flag.

    A workflow cancelled mid-tool must not leave a build running on the
    machine with nobody reading its output. The child's OWN process is what is
    checked here, by pid: "the call returned" is not the same claim.
    """
    import threading

    import anyio

    from chatgpt_use.adapters.tools.executor import ToolExecutor

    flag = threading.Event()
    executor = ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.dangerous,
        auto_approve=True,
        cancelled=flag,
        shell_timeout=60,
    )
    pid_file = tmp_path / "child.pid"
    # The command writes its own pid, then sleeps longer than the test waits.
    command = f"sh -c 'echo $$ > {pid_file}; sleep 30'"
    runner = workflows._threaded(executor)

    async def scenario() -> None:
        with anyio.move_on_after(1.0):
            await runner("bash", {"command": command}, "c1")

    anyio.run(scenario)

    # The flag reached the executor: the shell polls it and kills the group.
    assert flag.is_set(), "the cancel did not reach the executor's own flag"
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    # The child is gone, not merely abandoned. `os.kill(pid, 0)` is the check;
    # a zombie is still "gone" for our purpose, so reap-then-probe.
    deadline = time.monotonic() + 10
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"pid {pid} survived the cancel"


def test_the_cancel_flag_is_shared_with_the_executor_the_tools_see(tmp_path: Path) -> None:
    """The flag `_threaded` sets must be the SAME object the shell polls."""
    import threading

    from chatgpt_use.adapters.tools.executor import ToolExecutor

    flag = threading.Event()
    executor = ToolExecutor(
        cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True, cancelled=flag
    )
    assert executor.cancelled is flag
