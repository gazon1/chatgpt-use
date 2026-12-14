"""The cleanup of a run: the executor is closed on every path out of it.

The executor OWNS the processes the tool calls started, so the owner of the
resource closes it: the run finished, the run failed, the run was cancelled,
the browser never opened. And the answer the close gives - "nothing is left"
or "something is still running" - is reported, without ever replacing the
failure that stopped the run in the first place.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.cleanup import unclosed_executors
from chatgpt_use.application.requests import ReviewRequest, RunRequest
from chatgpt_use.domain.errors import ErrorKind, RequestStatus
from chatgpt_use.domain.packets import ToolOutcome


class _Executor:
    """An executor that records its close, and says how it went."""

    def __init__(self, closes: bool = True) -> None:
        self.closes = closes
        self.closes_seen = 0

    def close(self) -> bool:
        self.closes_seen += 1
        return self.closes

    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> Any:
        del arguments
        return ToolOutcome(
            id=call_id,
            ok=True,
            content="ok",
            operation=_OPERATIONS.get(name, ""),
            complete=True,
        )


class _Turn:
    def __init__(self, replies: list[str], fail: BaseException | None = None) -> None:
        self.replies = replies
        self.fail = fail
        self.sent: list[str] = []

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        del budget, images
        self.sent.append(message)
        if self.fail is not None:
            raise self.fail
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


class _Session:
    def __init__(self, turn: _Turn) -> None:
        self.turn = turn

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        del conversation_id, budget
        raise NotImplementedError


class _Channel:
    def __init__(self, turn: _Turn) -> None:
        self.session = _Session(turn)

    def hold(self) -> Any:
        channel = self

        class _Hold:
            async def __aenter__(self) -> _Session:
                return channel.session

            async def __aexit__(self, *_exc: object) -> None:
                return None

        return _Hold()


_OPERATIONS = {"read_file": "read", "git_diff": "diff"}

SPECS: list[dict[str, Any]] = [
    {"name": "read_file", "description": "read", "input_schema": {"type": "object"}},
    {"name": "git_diff", "description": "diff", "input_schema": {"type": "object"}},
]


def _calls(name: str, **arguments: Any) -> str:
    body = {"tool_calls": [{"id": "c1", "name": name, "input": arguments}]}
    return "```json\n" + json.dumps(body) + "\n```"


def _run(
    tmp_path: Path,
    executor: _Executor,
    *,
    turn: _Turn | None = None,
) -> Any:
    """One `run`, with the parts that matter replaced."""
    channel = _Channel(turn or _Turn([_calls("read_file", path="a.txt"), "done"]))
    return asyncio.run(
        workflows.run_run(
            RunRequest(task="do it", cwd=tmp_path),
            channel_factory=lambda _options: channel,
            tool_executor=lambda **_kw: executor,
            specs_for_profile=lambda profile: SPECS,
            say=lambda _line: None,
        )
    )


def test_the_executor_is_closed_when_the_run_finished(tmp_path: Path) -> None:
    """A run that finished still closes what it owns."""
    executor = _Executor()
    outcome = _run(tmp_path, executor)
    assert outcome.status is RequestStatus.completed
    assert executor.closes_seen == 1


def test_the_executor_is_closed_when_the_channel_could_not_be_built(tmp_path: Path) -> None:
    """A browser that never opened still leaves an executor to close."""
    executor = _Executor()

    def build(_options: Any) -> Any:
        raise RuntimeError("the browser did not start")

    outcome = asyncio.run(
        workflows.run_run(
            RunRequest(task="do it", cwd=tmp_path),
            channel_factory=build,
            tool_executor=lambda **_kw: executor,
            specs_for_profile=lambda profile: SPECS,
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert executor.closes_seen == 1, "the executor was not closed"


def test_the_executor_is_closed_when_the_run_failed(tmp_path: Path) -> None:
    """A run that failed still closes what it owns."""
    executor = _Executor()
    turn = _Turn([_calls("read_file", path="a.txt")], fail=RuntimeError("the model gave up"))
    outcome = _run(tmp_path, executor, turn=turn)
    assert outcome.status is RequestStatus.failed
    assert executor.closes_seen == 1, "the executor was not closed"


def test_the_executor_is_closed_when_the_run_was_cancelled(tmp_path: Path) -> None:
    """A cancelled run still closes what it owns."""
    executor = _Executor()

    async def _scenario() -> None:
        entered = asyncio.Event()

        class _Hanging:
            def hold(self) -> Any:
                class _Hold:
                    async def __aenter__(self) -> Any:
                        entered.set()
                        await asyncio.Event().wait()
                        raise AssertionError("unreachable")

                    async def __aexit__(self, *_exc: object) -> None:
                        return None

                return _Hold()

        task = asyncio.create_task(
            workflows.run_run(
                RunRequest(task="do it", cwd=tmp_path),
                channel_factory=lambda _options: _Hanging(),
                tool_executor=lambda **_kw: executor,
                specs_for_profile=lambda profile: SPECS,
                say=lambda _line: None,
            )
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_scenario())
    assert executor.closes_seen == 1, "the executor was not closed"


def test_a_close_that_could_not_stop_everything_is_reported(tmp_path: Path) -> None:
    """A run that worked, over a process that is still running, is not clean."""
    executor = _Executor(closes=False)
    outcome = _run(tmp_path, executor)
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "could not stop all processes" in outcome.error.message, outcome.error.message


def test_the_cleanup_failure_does_not_hide_the_failure_of_the_run(tmp_path: Path) -> None:
    """Both failures are reported, and the first one leads."""
    executor = _Executor(closes=False)
    turn = _Turn([_calls("read_file", path="a.txt")], fail=RuntimeError("the model gave up"))
    outcome = _run(tmp_path, executor, turn=turn)
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "the model gave up" in outcome.error.message, outcome.error.message
    assert "could not stop all processes" in outcome.error.message, outcome.error.message


def test_the_executor_is_closed_when_the_specs_could_not_be_built(tmp_path: Path) -> None:
    """A preparation that raises still closes what it created.

    The executor exists before the catalog of the profile is built, so a
    preparation that raises would leave it open - and an executor nobody
    closed owns processes nobody stops.
    """
    executor = _Executor()

    def broken_specs(profile: str) -> list[dict[str, Any]]:
        del profile
        raise RuntimeError("the catalog could not be built")

    outcome = asyncio.run(
        workflows.run_run(
            RunRequest(task="do it", cwd=tmp_path),
            channel_factory=lambda _options: _Channel(_Turn(["done"])),
            tool_executor=lambda **_kw: executor,
            specs_for_profile=broken_specs,
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert executor.closes_seen == 1, "the executor was not closed exactly once"


class _StubbornExecutor(_Executor):
    """An executor whose process refuses the first stops.

    The process is a REAL child: what is under test is the workflow's
    handling of an executor that could not stop it, and that handling has
    to end with the process really gone.
    """

    def __init__(self, failures: int) -> None:
        super().__init__(closes=True)
        self.failures = failures
        self.child = subprocess.Popen(
            [sys.executable, "-c", "import time\nwhile True:\n    time.sleep(0.05)\n"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def close(self) -> bool:
        self.closes_seen += 1
        if self.closes_seen <= self.failures:
            # The stop did not take: the process is still running.
            return False
        if self.child.poll() is None:
            self.child.kill()
            self.child.wait(timeout=30)
        return True

    def stop(self) -> None:
        """End the child, whatever the workflow did with the executor."""
        if self.child.poll() is None:
            self.child.kill()
            self.child.wait(timeout=30)


# -- review ------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path, git: Any) -> Path:
    """A real repository with one commit and one branch."""
    git("init", "-q", "-b", "main", cwd=tmp_path)
    git("config", "user.email", "t@example.com", cwd=tmp_path)
    git("config", "user.name", "T", cwd=tmp_path)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", ".", cwd=tmp_path)
    git("commit", "-qm", "first", cwd=tmp_path)
    return tmp_path


@dataclass
class _Workspace:
    """A worktree whose removal can be made to fail."""

    inner: Any = field(default_factory=worktree.GitWorktree)
    fails: bool = False
    cleaned: int = 0

    def prepare(self, cwd: Path, base: str, *, cancelled: threading.Event | None = None) -> Any:
        return self.inner.prepare(cwd, base, cancelled=cancelled)

    def cleanup(self, workspace: Any) -> None:
        self.cleaned += 1
        if self.fails:
            raise RuntimeError("the worktree is busy")
        self.inner.cleanup(workspace)


def _review(
    repo: Path,
    executor: _Executor,
    workspace: _Workspace,
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    monkeypatch.chdir(repo)
    said: list[str] = []
    turn = _Turn([_calls("git_diff"), _calls("read_file", path="a.txt"), "the review"])
    return asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=lambda _options: _Channel(turn),
            tool_executor=lambda **_kw: executor,
            specs_for_profile=lambda profile: SPECS,
            workspace=workspace,
            say=said.append,
        )
    )


def test_the_review_closes_the_executor_and_removes_the_worktree(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review that ends leaves nothing behind."""
    executor = _Executor()
    workspace = _Workspace()
    outcome = _review(repo, executor, workspace, monkeypatch)
    assert outcome.status is RequestStatus.completed, outcome.error
    assert executor.closes_seen == 1, "the executor was not closed"
    assert workspace.cleaned == 1, "the worktree was not removed"


def test_a_worktree_that_stays_does_not_keep_the_executor_open(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two cleanups are independent: one that fails does not skip the other."""
    executor = _Executor()
    workspace = _Workspace(fails=True)
    outcome = _review(repo, executor, workspace, monkeypatch)
    assert outcome.status is RequestStatus.failed
    assert executor.closes_seen == 1, "the executor was not closed"
    assert outcome.error is not None
    assert "could not remove the review worktree" in outcome.error.message, outcome.error.message


def test_a_process_that_stays_does_not_keep_the_worktree_on_the_disk(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other way round: the worktree goes, and the process is reported."""
    executor = _Executor(closes=False)
    workspace = _Workspace()
    outcome = _review(repo, executor, workspace, monkeypatch)
    assert outcome.status is RequestStatus.failed
    assert workspace.cleaned == 1, "the worktree was not removed"
    assert outcome.error is not None
    assert "could not stop all processes" in outcome.error.message, outcome.error.message


def test_the_review_keeps_the_payload_of_a_dry_run_over_a_failed_cleanup(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed cleanup does not change what the review said."""
    executor = _Executor(closes=False)
    workspace = _Workspace()
    outcome = _review(repo, executor, workspace, monkeypatch)
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.kind is ErrorKind.error
    assert outcome.text == "the review", "the payload of the review is still the payload"


def test_a_close_that_failed_once_is_tried_again_and_the_process_stops(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that could not stop the process is tried again.

    A stop that did not take is not the end of the story: the process may
    be gone by the next attempt, and the review that could not close its
    executor must not report a clean run over a process that is still
    running. The process here is a REAL child, and it is really gone.
    """
    executor = _StubbornExecutor(failures=1)
    workspace = _Workspace()
    try:
        outcome = _review(repo, executor, workspace, monkeypatch)
        assert outcome.status is RequestStatus.completed, outcome.error
        assert executor.closes_seen >= 2, "the close was not tried again"
        assert executor.child.poll() is not None, "the process is still running"
    finally:
        executor.stop()


def test_an_executor_that_could_not_be_closed_is_not_left_without_an_owner(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process nobody could stop keeps an owner that can still stop it.

    The close of the review does not make the process go away, and the
    executor is the only thing that can stop it. So the executor is not
    forgotten: it is kept by the owner of the leftovers, and the outcome
    says honestly that the cleanup did not finish.
    """
    executor = _StubbornExecutor(failures=workflows.CLOSE_ATTEMPTS)
    workspace = _Workspace()
    before = unclosed_executors().pending
    try:
        outcome = _review(repo, executor, workspace, monkeypatch)
        assert outcome.status is RequestStatus.failed
        assert outcome.error is not None
        assert "could not stop all processes" in outcome.error.message, outcome.error.message
        assert executor.child.poll() is None, "the process is not running any more"
        # The executor was not forgotten: the owner of the leftovers has it.
        assert unclosed_executors().pending == before + 1, "the owner does not have the executor"

        # And the owner can still stop what it owns.
        unclosed_executors().close_all()
        assert executor.child.poll() is not None, "the process is still running"
        assert unclosed_executors().pending == before, "the owner kept a closed executor"
    finally:
        executor.stop()
