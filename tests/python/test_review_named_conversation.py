"""A review in a named conversation, with a visible chat title (issue #71).

The named conversation is the contract `ask` already has: the name maps to a
ChatGPT conversation id under ~/.chatgpt-use/conversations/, so two reviews of
one PR share ONE conversation instead of racing to create a second one.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.requests import ChannelOptions, ReviewRequest
from chatgpt_use.application.use_cases import AgentWorkflowPorts, Ports
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.packets import ToolOutcome, ToolResult
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths

FENCE = chr(96) * 3


def _calls(name: str, **arguments: Any) -> str:
    body = {"tool_calls": [{"id": "c1", "name": name, "input": arguments}]}
    return FENCE + "json\n" + json.dumps(body) + "\n" + FENCE


class FakeTurn:
    """A turn that can gain an id, and says so when it does.

    `latch_id` is the id ChatGPT hands out with the first turn: the fake
    latches exactly like the real turn does, so the title hook runs where
    the id appears.
    """

    def __init__(
        self,
        replies: list[str],
        *,
        conversation_id: str | None = None,
        order: list[str] | None = None,
        latch_id: str | None = None,
        late_id: str | None = None,
        raise_on_call: int | None = None,
        not_submitted_on_call: int | None = None,
        latch_budget: float | None = None,
        delay: float = 0.0,
    ) -> None:
        self.replies = list(replies)
        self.sent: list[str] = []
        self.conversation_id = conversation_id
        self.order = order if order is not None else []
        self.latch_id = latch_id
        self.late_id = late_id
        self.raise_on_call = raise_on_call
        self.not_submitted_on_call = not_submitted_on_call
        self.latch_budget = latch_budget
        self.delay = delay
        self._hooks: list[Any] = []

    def on_latch(self, hook: Any) -> None:
        self._hooks.append(hook)

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        self.order.append("prompt")
        if self.delay:
            time.sleep(self.delay)
        if self.not_submitted_on_call is not None and len(self.sent) == self.not_submitted_on_call:
            raise AppError(
                ErrorKind.not_submitted,
                "the prompt was not sent: the page was closed",
                submitted=Submitted.no,
            )
        if self.raise_on_call is not None and len(self.sent) == self.raise_on_call:
            raise RuntimeError("the turn died")
        if self.conversation_id is None and self.latch_id is not None:
            self.conversation_id = self.latch_id
            # The hook is told what is left of the turn: a title operation
            # opens no budget of its own.
            left = self.latch_budget
            if left is None:
                left = 30.0 if budget is None else float(budget)
            for hook in self._hooks:
                await hook(self.latch_id, left)
        reply = self.replies[min(len(self.sent), len(self.replies)) - 1]
        if self.late_id is not None and self.conversation_id is None:
            # The id shows up AFTER the last turn, without a latch: the
            # conversation exists, but nothing announced it while it was
            # being born.
            self.conversation_id = self.late_id
        return reply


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
        self.timeouts: list[float] = []
        self.title_ok = title_ok

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError

    async def set_title(self, title: str, *, timeout: float) -> bool:
        self.titles.append(title)
        self.timeouts.append(timeout)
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
    def close(self) -> bool:
        """The fake owns nothing, so closing it always succeeds."""
        return True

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
    assert store.load("pr-3373").conversation_id == "c-first"  # ty: ignore[missing-union-attribute]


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


def test_a_new_conversation_is_titled_when_the_id_appears(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new conversation is named the moment it has an id, not at the end.

    The title is set where the id appears -- inside the first turn -- so a
    review that dies later still leaves a named conversation behind.
    """
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(FakeTurn(REVIEW_REPLIES, order=order, latch_id="c-new"), order=order)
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
    assert order[0] == "prompt", "the id appears with the first turn"
    assert order.index("title") == 1, "the title is set as soon as the id is there"
    assert order[-1] != "title", "the title is not deferred to the end of the review"


def test_the_title_never_outlives_the_turn_that_carries_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rename runs inside a turn, so it cannot outlive the turn.

    The turn hands the title operation what is left of its own budget: a
    slow page must not make the turn overrun.
    """
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, latch_id="c-new", latch_budget=4.0), order=order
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
    assert session.timeouts == [4.0], "the rename is bounded by the turn"


def test_a_turn_with_no_time_left_gets_no_rename(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn that is over gets no rename: not even a moment of one."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, latch_id="c-new", latch_budget=0.0), order=order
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
    assert session.titles == [], "the rename was started without any time for it"
    assert session.timeouts == [], "the rename was given a budget of its own"
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "no time left" in outcome.error.message


@pytest.mark.parametrize("budget", [0.1, 0.7])
def test_the_rename_gets_what_is_left_of_the_turn(
    repo: Path, monkeypatch: pytest.MonkeyPatch, budget: float
) -> None:
    """A tenth of a second is a tenth of a second, not half a second.

    The rename is a part of the turn: it gets what the turn has left, and
    never a minimum of its own -- a minimum would outlive the turn it
    belongs to.
    """
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, latch_id="c-new", latch_budget=budget), order=order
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
    assert session.timeouts == [budget], "the rename was given a budget of its own"


def test_a_standalone_title_has_a_budget_of_its_own(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A title set outside a turn still has a bound of its own."""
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
    assert session.timeouts == [workflows.TITLE_BUDGET]


def test_a_new_conversation_keeps_its_id_when_the_title_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rename that fails keeps the conversation and reports the truth.

    The prompt was sent and the conversation exists, so the run is failed
    but it is NOT a "nothing happened" failure.
    """
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, latch_id="c-new"), order=order, title_ok=False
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
    assert outcome.error.submitted is Submitted.yes
    assert outcome.text == "the review", "the review is reported, not thrown away"
    assert session.turn.conversation_id == "c-new", "the id is kept"
    assert len(session.titles) == 1, "the title is tried once, not in a loop"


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
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, late_id="c-late"), order=order, title_ok=False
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
    assert outcome.error.submitted is Submitted.yes
    assert outcome.text == "the review"


def test_a_send_that_failed_never_reaches_the_title(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prompt that was never sent has no conversation to name.

    The rename is not attempted: there is nothing to rename, and the
    failure it would report is a failure of a conversation that does not
    exist.
    """
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, not_submitted_on_call=1), order=order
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
    assert outcome.error.submitted is Submitted.no, "the prompt was never sent"
    assert session.titles == [], "there was no conversation to name"


def test_a_review_without_a_conversation_id_never_renames(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No id, no rename: the outcome of the review is left as it is."""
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
    assert session.titles == [], "a conversation without an id cannot be renamed"
    assert outcome.status is RequestStatus.completed, outcome.error


def test_a_rename_that_starts_after_the_budget_is_gone_never_starts(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback rename spends what is LEFT of the budget.

    The latch never fired and the conversation has an id, so the fallback
    would rename it -- but the review has used the caller's budget up, so
    there is nothing left to spend on it. A rename that starts now would
    get a fresh budget of its own, and the run would outlive the timeout
    the caller gave it.
    """
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, late_id="c-late", delay=1.2), order=order
    )
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", chat_title="#3373", channel=ChannelOptions(timeout=1)),
            channel_factory=lambda _options: FakeChannel(session),
            tool_executor=lambda **_kw: RecordingExecutor(),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert session.titles == [], "a rename was started with a budget of its own"
    assert outcome.status is RequestStatus.failed, "the title that was asked for is not there"
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.yes, "the prompt WAS sent"


def test_a_rename_that_failed_does_not_send_the_prompt_again(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed rename is not a reason to send anything again."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, late_id="c-late"), order=order, title_ok=False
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
    assert len(session.turn.sent) == len(REVIEW_REPLIES), "the prompt was sent once"
    assert len(session.titles) == 1, "the title was tried once, not in a loop"


def test_a_review_that_breaks_after_the_id_still_leaves_a_named_conversation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A review that fails later does not take the name with it."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(
        FakeTurn(REVIEW_REPLIES, order=order, latch_id="c-new", raise_on_call=2), order=order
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
    assert "the turn died" in outcome.error.message
    assert session.titles == ["#3373"], "the name was set before the review broke"


def test_a_title_without_a_conversation_name_titles_the_new_conversation(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A title on its own names the conversation the review creates."""
    monkeypatch.chdir(repo)
    order: list[str] = []
    session = FakeSession(FakeTurn(REVIEW_REPLIES, order=order, latch_id="c-new"), order=order)

    def factory(options: Any, *, conversation_id: str | None = None, on_latch: Any = None) -> Any:
        return FakeChannel(session)

    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", chat_title="#3373"),
            channel=factory,
            ports=_ports(),
        )
    )
    assert outcome.status is RequestStatus.completed, outcome.error
    assert session.titles == ["#3373"]


def test_a_blank_title_is_refused_before_anything_is_opened(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A title that is only whitespace is a bad value, not a run to do."""
    monkeypatch.chdir(repo)
    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", chat_title="   "),
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: pytest.fail("no tool may run"),
            specs_for_profile=lambda profile: SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.no
    assert "must not be empty" in outcome.error.message


# -- a name that could not be written ---------------------------------------


class _BrokenConvo:
    """A conversation whose write fails: the disk said no."""

    def __init__(self, error: Exception, attempts: list[str]) -> None:
        self.error = error
        self.attempts = attempts

    def load(self) -> None:
        return None

    def ensure(self, conversation_id: str) -> None:
        self.attempts.append(conversation_id)
        raise self.error


class _BrokenStore:
    """A store whose every write fails."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.attempts: list[str] = []

    def locked(self, name: str, *, timeout: float | None = None) -> Any:
        store = self

        class _Lock:
            def __enter__(self) -> _BrokenConvo:
                return _BrokenConvo(store.error, store.attempts)

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Lock()


def test_a_name_that_could_not_be_written_fails_the_run_and_says_the_prompt_was_sent(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed write reaches the outcome, not only stderr.

    The conversation was created and the prompt was sent; only the local
    binding to the name was lost, so the next run of that name creates
    another conversation. The run says exactly that.
    """
    monkeypatch.chdir(repo)
    store = _BrokenStore(OSError("no space left on device"))

    def factory(options: Any, *, conversation_id: str | None = None, on_latch: Any = None) -> Any:
        if on_latch is not None:
            on_latch("c-first")
        return FakeChannel(FakeSession(FakeTurn(REVIEW_REPLIES, conversation_id="c-first")))

    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", conversation="pr-3373"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.yes, "the prompt WAS sent"
    assert "could not be saved" in outcome.error.message
    assert "durably saved" in outcome.error.message
    assert "was not changed" not in outcome.error.message, "the disk may have been changed"
    assert outcome.text == "the review", "the review is reported, not thrown away"
    assert store.attempts == ["c-first", "c-first"], "the write is tried once more"
