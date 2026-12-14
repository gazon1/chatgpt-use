"""The fourteenth round of the review of PR #75.

Four findings, four contracts:

- a persistence failure reaches the outcome whatever the turn did, and the
  error it names is the FIRST one -- the write that lost the name, not the
  retry that failed after it;
- a write that worked is not written again;
- a diagnostic that cannot be printed does not take the failure with it;
- the name of a project is the name of the project, and a row of a list is
  not the list (the DOM half of this round lives in `scripts/dom-fixtures.mjs`).
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.channel import Channel, Session, TurnPort
from chatgpt_use.application.requests import AskRequest, ReviewRequest
from chatgpt_use.application.use_cases import AgentWorkflowPorts, Ports
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import ConversationStoreError
from chatgpt_use.domain.packets import ToolOutcome, ToolResult
from chatgpt_use.domain.turn import CloseOutcome, Deadline
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths

FENCE = chr(96) * 3


def _calls(name: str, **arguments: Any) -> str:
    body = {"tool_calls": [{"id": "c1", "name": name, "input": arguments}]}
    return FENCE + "json\n" + json.dumps(body) + "\n" + FENCE


# -- the named ask -----------------------------------------------------------


class FakePrompt:
    """A turn that answers, or that fails after the prompt was sent."""

    def __init__(self, *replies: str, conversation: str | None = "c-first") -> None:
        self.script = list(replies) or ["the answer"]
        self.sent: list[str] = []
        self._conversation = conversation
        self._submitted = False
        self.failure: AppError | None = None

    @property
    def timeout(self) -> float:
        return 30.0

    @property
    def submitted(self) -> bool:
        return self._submitted

    @submitted.setter
    def submitted(self, value: bool) -> None:
        self._submitted = value

    @property
    def conversation_id(self) -> str | None:
        return self._conversation

    async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        self.sent.append(message)
        self.submitted = True
        if self.failure is not None:
            raise self.failure
        return self.script[min(len(self.sent) - 1, len(self.script) - 1)]

    async def send_attempts(
        self,
        messages: Any,
        *,
        deadline: Deadline | None = None,
        images: Sequence[str] = (),
    ) -> str:
        payload = await messages.__anext__()
        return await self.run(payload, budget=30.0, images=images)


class FakeSurface:
    async def __aenter__(self) -> FakeSurface:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class FakeSession:
    def __init__(self, prompt: FakePrompt) -> None:
        self.turn: TurnPort = prompt

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        raise AssertionError("not used")

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise AssertionError("not used")

    async def refresh(self, connector: str, url: str, *, timeout: float):
        raise AssertionError("not used")

    async def set_title(self, title: str, *, timeout: float) -> bool:
        raise AssertionError("not used")

    async def close(self, *, timeout: float) -> CloseOutcome:
        raise AssertionError("not used")


class FakeOpener:
    def __init__(self, prompt: FakePrompt) -> None:
        self.prompt = prompt

    async def open(self) -> Session:
        return FakeSession(self.prompt)


class _NoUpgrade:
    def current_version(self) -> str:
        raise AssertionError("upgrade is not used by ask")

    def latest_version(self) -> str:
        raise AssertionError("upgrade is not used by ask")

    def skill_installs(self) -> list:
        raise AssertionError("upgrade is not used by ask")

    def install(self, latest: str) -> tuple[bool, str]:
        raise AssertionError("upgrade is not used by ask")

    def refresh(self, skill: object) -> tuple[bool, str]:
        raise AssertionError("upgrade is not used by ask")


def _ports(say: Any = None) -> Ports:
    return Ports(upgrade=_NoUpgrade(), say=say)  # ty: ignore[invalid-argument-type]


class _FailingConvo:
    """A conversation whose write fails -- differently every time.

    The first failure is the write that lost the name; the second is the
    retry that found the disk still unhappy. The two are different errors on
    purpose: the outcome has to name the first one.
    """

    def __init__(self, errors: list[Exception], attempts: list[str]) -> None:
        self.errors = list(errors)
        self.attempts = attempts

    def load(self) -> None:
        return None

    def ensure(self, conversation_id: str) -> None:
        self.attempts.append(conversation_id)
        error = self.errors.pop(0) if self.errors else RuntimeError("the disk is still unhappy")
        raise error

    @property
    def name(self) -> str:
        return "review"

    @property
    def path(self) -> Path:
        return Path("/nowhere/review.json")


class _FailingStore:
    """A store whose every write fails, with an error of its own."""

    def __init__(self, errors: list[Exception]) -> None:
        self.errors = list(errors)
        self.attempts: list[str] = []

    def locked(self, name: str, *, timeout: float | None = None) -> Any:
        store = self

        class _Lock:
            def __enter__(self) -> _FailingConvo:
                return _FailingConvo(store.errors, store.attempts)

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Lock()


def _ask_factory(
    sent: list[str], *, failure: AppError | None = None, replies: tuple[str, ...] = ()
):
    def factory(options: Any, *, conversation_id: str | None = None, on_latch: Any = None) -> Any:
        prompt = FakePrompt(*replies)
        prompt.failure = failure

        async def counting(message: str, *, budget: float, images: Sequence[str] = ()) -> str:
            sent.append(message)
            prompt.submitted = True
            if prompt.failure is not None:
                raise prompt.failure
            return prompt.script[min(len(sent) - 1, len(prompt.script) - 1)]

        prompt.run = counting
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None:
            on_latch("c-first")
        return channel

    return factory


def test_a_persistence_failure_reaches_the_outcome_of_an_unparseable_reply(tmp_path: Path) -> None:
    """A reply that could not be parsed does not swallow the failure of the write.

    The prompt was sent, the reply came back, and the reply is not a JSON
    value. The name of the conversation could not be written -- twice, with
    two different errors -- and the stderr that should have said so is
    broken. The outcome still says all of it: the reply that could not be
    parsed, the write that failed, and the fact that the prompt was sent
    (review, round fourteen).
    """
    store = _FailingStore(
        [
            ConversationStoreError("no space left on device"),
            PermissionError("permission denied"),
        ]
    )
    sent: list[str] = []
    schema = tmp_path / "schema.json"
    schema.write_text('{"type": "object"}', encoding="utf-8")

    def broken_say(line: str) -> None:
        raise OSError("the stderr is closed")

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review", output_schema=schema),
            channel=_ask_factory(sent, replies=("not json at all",)),
            ports=_ports(broken_say),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    message = outcome.error.message
    assert "no JSON value found" in message, message
    assert "the conversation name could not be saved" in message, message
    assert "no space left on device" in message, "the FIRST error is the one that is reported"
    assert "permission denied" not in message, "the retry's error does not replace it"
    assert outcome.error.submitted is Submitted.yes, "the reply came back: the prompt was sent"
    assert len(sent) == 1, "the prompt is sent once"


def test_a_persistence_failure_reaches_the_outcome_of_an_incomplete_turn(tmp_path: Path) -> None:
    """A turn that did not finish still says that the name was not saved.

    The prompt was sent and the reply did not finish. The name of the
    conversation could not be written, and the stderr that should have said
    so is broken. The outcome says both: the turn did not finish, and the
    name is not on the disk -- and it does not claim the prompt was never
    sent (review, round fourteen).
    """
    store = _FailingStore(
        [
            ConversationStoreError("no space left on device"),
            PermissionError("permission denied"),
        ]
    )
    sent: list[str] = []

    def broken_say(line: str) -> None:
        raise OSError("the stderr is closed")

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=_ask_factory(
                sent,
                failure=AppError(
                    ErrorKind.incomplete,
                    "the reply did not finish",
                    submitted=Submitted.yes,
                ),
            ),
            ports=_ports(broken_say),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    message = outcome.error.message
    assert "the reply did not finish" in message, message
    assert "the conversation name could not be saved" in message, message
    assert "no space left on device" in message, "the FIRST error is the one that is reported"
    assert "permission denied" not in message, "the retry's error does not replace it"
    assert outcome.error.submitted is Submitted.yes, "the prompt WAS sent"
    assert len(sent) == 1


def test_a_write_that_worked_is_not_written_again(tmp_path: Path) -> None:
    """A save that worked is not saved again.

    The write of the name happened in the background and it worked. A second
    write is a second chance to fail for nothing -- and a failure there
    would report a save that did happen as one that did not (review, round
    fourteen).
    """
    paths = Paths(home=tmp_path)
    store = ConversationStore(paths)
    attempts: list[str] = []
    real_locked = store.locked

    @contextmanager
    def locked(name: str, *, timeout: float | None = None):
        with real_locked(name, timeout=timeout) as convo:
            original = convo.ensure

            def ensure(conversation_id: str):
                attempts.append(conversation_id)
                return original(conversation_id)

            class Counting:
                def load(self):
                    return convo.load()

                def ensure(self, conversation_id: str):
                    return ensure(conversation_id)

                @property
                def name(self):
                    return convo.name

                @property
                def path(self):
                    return convo.path

            yield Counting()

    store.locked = locked
    sent: list[str] = []
    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=_ask_factory(sent),
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert attempts == ["c-first"], "the name is written once, and once is enough"
    assert store.load("review").conversation_id == "c-first"  # ty: ignore[missing-union-attribute]


# -- the named review -------------------------------------------------------


SPECS = [
    {"name": "read_file", "description": "read", "input_schema": {"type": "object"}},
    {"name": "git_diff", "description": "diff", "input_schema": {"type": "object"}},
]

REVIEW_REPLIES = [_calls("git_diff"), _calls("read_file", path="a.txt"), "the review"]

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


class ReviewTurn:
    def __init__(self, replies: list[str], conversation_id: str | None = None) -> None:
        self.replies = list(replies)
        self.sent: list[str] = []
        self.conversation_id = conversation_id

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        self.sent.append(message)
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


class ReviewSession:
    def __init__(self, turn: ReviewTurn) -> None:
        self.turn = turn

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError

    async def set_title(self, title: str, *, timeout: float) -> bool:
        return True


class ReviewChannel:
    def __init__(self, session: ReviewSession) -> None:
        self.session = session

    def hold(self) -> Any:
        channel = self

        class _Hold:
            async def __aenter__(self) -> ReviewSession:
                return channel.session

            async def __aexit__(self, *_exc: object) -> None:
                return None

        return _Hold()


def _agent_ports() -> Ports:
    return Ports(
        upgrade=_NoUpgrade(),  # ty: ignore[invalid-argument-type]
        agent=AgentWorkflowPorts(
            tool_specs=lambda profile: SPECS,
            tool_executor=lambda **_kw: RecordingExecutor(),
            workspace=worktree.GitWorktree(),
        ),
    )


def test_the_review_path_reports_the_first_write_error(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review says the write that lost the name, not the retry.

    The write of the name failed, and the retry failed with another error.
    The outcome names the first one: it is the write that lost the name, and
    the retry only says that the disk is still unhappy (review, round
    fourteen).
    """
    monkeypatch.chdir(repo)
    store = _FailingStore(
        [
            ConversationStoreError("no space left on device"),
            PermissionError("permission denied"),
        ]
    )

    def factory(options: Any, *, conversation_id: str | None = None, on_latch: Any = None) -> Any:
        if on_latch is not None:
            on_latch("c-first")
        turn = ReviewTurn(REVIEW_REPLIES, conversation_id="c-first")
        return ReviewChannel(ReviewSession(turn))

    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", conversation="review"),
            channel=factory,
            ports=_agent_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    message = outcome.error.message
    assert "could not be saved" in message, message
    assert "no space left on device" in message, "the FIRST error is the one that is reported"
    assert "permission denied" not in message, "the retry's error does not replace it"
    assert store.attempts == ["c-first", "c-first"], "the write is tried once more"


# -- the cleanup of a dry run -----------------------------------------------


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


def test_a_broken_stderr_does_not_hide_the_cleanup_failure(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup that failed is a failure of the run, whatever the stderr does.

    The worktree could not be removed, and the note about it could not be
    printed: the stderr is closed. The failure still reaches the outcome --
    the run is failed, the directory that is still on the disk is named, and
    the payload of the preview is the payload (review, round fourteen).
    """
    monkeypatch.chdir(repo)

    class BusyWorkspace:
        def __init__(self) -> None:
            self.inner = worktree.GitWorktree()

        def prepare(self, cwd: Path, base: str, *, cancelled: threading.Event | None = None) -> Any:
            return self.inner.prepare(cwd, base, cancelled=cancelled)

        def cleanup(self, workspace: Any) -> None:
            raise RuntimeError("the worktree is busy")

    def broken_say(line: str) -> None:
        raise OSError("the stderr is closed")

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main", dry_run=True),
            channel_factory=lambda _options: pytest.fail("no channel may be built"),
            tool_executor=lambda **_kw: pytest.fail("no tool may run"),
            specs_for_profile=lambda profile: SPECS,
            workspace=BusyWorkspace(),
            say=broken_say,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "could not remove the review worktree" in outcome.error.message
    assert "the worktree is busy" in outcome.error.message, "the REAL failure is kept"
    assert outcome.text, "the payload of the preview is still the payload"
