"""A review in a named conversation, with a visible chat title (issue #71).

The named conversation is the contract `ask` already has: the name maps to a
ChatGPT conversation id under ~/.chatgpt-use/conversations/, so two reviews of
one PR share ONE conversation instead of racing to create a second one.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.requests import ReviewRequest
from chatgpt_use.application.use_cases import AgentWorkflowPorts, Ports
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.domain.errors import RequestStatus, Submitted
from chatgpt_use.domain.packets import ToolOutcome, ToolResult
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths

FENCE = chr(96) * 3


def _calls(name: str, **arguments: Any) -> str:
    body = {"tool_calls": [{"id": "c1", "name": name, "input": arguments}]}
    return FENCE + "json\n" + json.dumps(body) + "\n" + FENCE


class FakeTurn:
    def __init__(
        self,
        replies: list[str],
        *,
        conversation_id: str | None = None,
        order: list[str] | None = None,
    ) -> None:
        self.replies = list(replies)
        self.sent: list[str] = []
        self.conversation_id = conversation_id
        self.order = order if order is not None else []

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        self.order.append("prompt")
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


class FakeSession:
    def __init__(
        self,
        turn: FakeTurn,
        *,
        order: list[str] | None = None,
        title_ok: bool = True,
    ) -> None:
        self.turn = turn
        self.order = order if order is not None else []
        self.titles: list[str] = []
        self.title_ok = title_ok

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError

    async def set_title(self, title: str, *, timeout: float) -> bool:
        self.titles.append(title)
        self.order.append("title")
        return self.title_ok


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
    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> ToolResult:
        path = arguments.get("path") if name == "read_file" else None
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

#: A review that fetched the diff and read a source file: the evidence a
#: completed review needs.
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


def _ports() -> Ports:
    return Ports(
        upgrade=_NoUpgrade(),  # type: ignore[arg-type]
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


# -- the named conversation --------------------------------------------------


def test_a_named_review_reuses_the_stored_conversation(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two reviews of one PR share ONE conversation."""
    monkeypatch.chdir(repo)
    store = ConversationStore(Paths(home=tmp_path / "home"))
    opened: list[str | None] = []

    def factory(options: Any, *, conversation_id: str | None = None, on_latch: Any = None) -> Any:
        opened.append(conversation_id)
        if on_latch is not None:
            on_latch("c-first")
        return FakeChannel(FakeSession(FakeTurn(REVIEW_REPLIES, conversation_id="c-first")))

    async def run() -> Any:
        first = await execute_request(
            ReviewRequest(base="main", conversation="pr-3373"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
        assert first.status is RequestStatus.completed, first.error
        second = await execute_request(
            ReviewRequest(base="main", conversation="pr-3373"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
        assert second.status is RequestStatus.completed, second.error

    asyncio.run(run())
    assert opened == [None, "c-first"]
    assert store.load("pr-3373").conversation_id == "c-first"  # type: ignore[union-attr]


def test_a_named_review_without_a_store_fails_instead_of_guessing(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No store means no mapping: the run fails, it does not open a chat."""
    monkeypatch.chdir(repo)
    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", conversation="pr-3373"),
            channel=lambda *_a, **_k: pytest.fail("the browser must not open"),
            ports=_ports(),
            conversations=None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "not wired" in outcome.error.message


def test_a_named_review_refuses_an_unsafe_name(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(repo)
    store = ConversationStore(Paths(home=tmp_path / "home"))
    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", conversation="../escape"),
            channel=lambda *_a, **_k: pytest.fail("the browser must not open"),
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed


# -- the visible title -------------------------------------------------------


def test_a_reused_conversation_is_titled_before_the_prompt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chat the reviewer fills is already the one the caller asked for."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, conversation_id="c-first", order=order), order=order
    )
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", chat_title="#3373"),
            channel_factory=lambda _options: FakeChannel(session),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed, outcome.error
    assert session.titles == ["#3373"]
    assert order[0] == "title", "the title must be set before the first prompt"


def test_a_new_conversation_is_titled_after_the_review(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new conversation only has an id with its first turn."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(FakeTurn(REVIEW_REPLIES, order=order), order=order)
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", chat_title="#3373"),
            channel_factory=lambda _options: FakeChannel(session),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.completed, outcome.error
    assert session.titles == ["#3373"]
    assert order[-1] == "title", "the title is set once the conversation exists"


def test_a_title_that_cannot_be_set_fails_the_review_before_the_prompt(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A title that did not stick is a failure of this run, not a retry."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, conversation_id="c-first", order=order),
        order=order,
        title_ok=False,
    )
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", chat_title="#3373"),
            channel_factory=lambda _options: FakeChannel(session),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.no
    assert session.turn.sent == [], "no prompt may be sent when the title failed"


def test_a_title_that_cannot_be_set_after_the_review_keeps_the_review(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review happened; the title is what failed, and both are reported."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(FakeTurn(REVIEW_REPLIES, order=order), order=order, title_ok=False)
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", chat_title="#3373"),
            channel_factory=lambda _options: FakeChannel(session),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.yes
    assert outcome.text == "the review"
