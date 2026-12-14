"""The fifteenth round of the review of PR #75.

Six findings, six contracts:

- a write that failed once and worked again is not a failure of the name,
  and it is warned about once -- after the retry, not before it;
- a write that failed twice is warned about ONCE, and the outcome names the
  first failure;
- the review does not claim that the disk was left unchanged: what it could
  not establish is the DURABILITY of the mapping;
- a receipt that could not be written is a failure of the command, even when
  the stderr that should have said so is broken;
- contradictory project identities establish nothing at all (the DOM half of
  this round lives in `scripts/dom-fixtures.mjs`).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application.ask import AskInput
from chatgpt_use.application.ask import Ports as AskPorts
from chatgpt_use.application.ask import execute as run_ask
from chatgpt_use.application.channel import Channel, Session, TurnPort
from chatgpt_use.application.requests import AskRequest, ReviewRequest
from chatgpt_use.application.use_cases import AgentWorkflowPorts, Ports
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.models import ConversationStoreError
from chatgpt_use.domain.packets import ToolOutcome, ToolResult
from chatgpt_use.domain.turn import CloseOutcome
from chatgpt_use.infrastructure import receipts as receipts_module
from chatgpt_use.infrastructure.receipts import ReceiptStore

FENCE = chr(96) * 3


def _calls(name: str, **arguments: Any) -> str:
    body = {"tool_calls": [{"id": "c1", "name": name, "input": arguments}]}
    return FENCE + "json\n" + json.dumps(body) + "\n" + FENCE


# -- the named ask -----------------------------------------------------------


class FakePrompt:
    """A turn that answers."""

    def __init__(self, *replies: str, conversation: str | None = "c-first") -> None:
        self.script = list(replies) or ["the answer"]
        self.sent: list[str] = []
        self._conversation = conversation
        self._submitted = False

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
        return self.script[min(len(self.sent) - 1, len(self.script) - 1)]

    async def send_attempts(
        self,
        messages: Any,
        *,
        deadline: Any = None,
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


class _FlakyConvo:
    """A conversation whose writes fail as many times as it was told to."""

    def __init__(self, store: _FlakyStore) -> None:
        self.store = store

    def load(self) -> None:
        return None

    def ensure(self, conversation_id: str) -> None:
        self.store.attempts.append(conversation_id)
        if self.store.errors:
            raise self.store.errors.pop(0)

    @property
    def name(self) -> str:
        return "review"

    @property
    def path(self) -> Path:
        return Path("/nowhere/review.json")


class _FlakyStore:
    """A store whose writes fail a given number of times, and then work."""

    def __init__(self, errors: list[Exception]) -> None:
        self.errors = list(errors)
        self.attempts: list[str] = []

    def locked(self, name: str, *, timeout: float | None = None) -> Any:
        store = self

        class _Lock:
            def __enter__(self) -> _FlakyConvo:
                return _FlakyConvo(store)

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Lock()


def _ask_factory(sent: list[str]):
    def factory(options: Any, *, conversation_id: str | None = None, on_latch: Any = None) -> Any:
        prompt = FakePrompt()

        async def counting(message: str, *, budget: float, images: Sequence[str] = ()) -> str:
            sent.append(message)
            prompt.submitted = True
            return prompt.script[0]

        prompt.run = counting
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None:
            on_latch("c-first")
        return channel

    return factory


def test_a_write_that_worked_again_is_not_warned_about() -> None:
    """The write failed once and the retry worked: the name is on the disk.

    The warning that the write failed was said BEFORE the retry, so it
    described a state that did not last: the retry wrote the name, and the
    stderr said that the name was not saved. The warning waits for the retry
    now, and there is nothing to warn about (review, round fifteen).
    """
    store = _FlakyStore([ConversationStoreError("the disk was busy")])
    said: list[str] = []
    sent: list[str] = []

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=_ask_factory(sent),
            ports=_ports(said.append),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert store.attempts == ["c-first", "c-first"], "the write is tried once more"
    warnings = [line for line in said if "could not be saved" in line]
    assert warnings == [], f"the name IS on the disk: {warnings}"


def test_a_write_that_failed_twice_is_warned_about_once() -> None:
    """Two failures, one warning, and the FIRST error in the outcome.

    The write failed and the retry failed too. The stderr used to carry the
    warning twice -- once for the write, once for the retry -- and the
    outcome named the first failure (review, round fifteen).
    """
    store = _FlakyStore(
        [
            ConversationStoreError("no space left on device"),
            PermissionError("permission denied"),
        ]
    )
    said: list[str] = []
    sent: list[str] = []

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=_ask_factory(sent),
            ports=_ports(said.append),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert "no space left on device" in outcome.error.message, outcome.error.message
    assert "permission denied" not in outcome.error.message, "the FIRST error is the one"
    warnings = [line for line in said if "could not be saved" in line]
    assert len(warnings) == 1, f"the failure is said once: {warnings}"
    assert "no space left on device" in warnings[0], warnings[0]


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


def _agent_ports(say: Any = None) -> Ports:
    return Ports(
        upgrade=_NoUpgrade(),  # ty: ignore[invalid-argument-type]
        say=say,
        agent=AgentWorkflowPorts(
            tool_specs=lambda profile: SPECS,
            tool_executor=lambda **_kw: RecordingExecutor(),
            workspace=worktree.GitWorktree(),
        ),
    )


def _review_factory():
    def factory(options: Any, *, conversation_id: str | None = None, on_latch: Any = None) -> Any:
        if on_latch is not None:
            on_latch("c-first")
        turn = ReviewTurn(REVIEW_REPLIES, conversation_id="c-first")
        return ReviewChannel(ReviewSession(turn))

    return factory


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


def test_the_review_says_nothing_when_the_retry_worked(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review warns only when the name really is not on the disk.

    The write of the name failed and the retry worked. The warning was said
    when the write failed, before anybody knew whether the retry would work,
    so it described a state that did not last (review, round fifteen).
    """
    monkeypatch.chdir(repo)
    store = _FlakyStore([ConversationStoreError("the disk was busy")])
    said: list[str] = []

    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", conversation="review"),
            channel=_review_factory(),
            ports=_agent_ports(said.append),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert store.attempts == ["c-first", "c-first"], "the write is tried once more"
    warnings = [line for line in said if "could not be saved" in line]
    assert warnings == [], f"the name IS on the disk: {warnings}"


def test_the_review_warns_once_and_does_not_claim_the_disk_was_unchanged(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failure is said once, and it says what is really unknown.

    The write failed and the retry failed too. The failure is said once,
    and the outcome does not claim that the name on disk was left unchanged:
    the mapping may well have been replaced, and what could not be
    established is its DURABILITY (review, round fifteen).
    """
    monkeypatch.chdir(repo)
    store = _FlakyStore(
        [
            ConversationStoreError("no space left on device"),
            PermissionError("permission denied"),
        ]
    )
    said: list[str] = []

    outcome = asyncio.run(
        execute_request(
            ReviewRequest(base="main", conversation="review"),
            channel=_review_factory(),
            ports=_agent_ports(said.append),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    message = outcome.error.message
    assert "could not be saved" in message, message
    assert "no space left on device" in message, "the FIRST error is the one that is reported"
    assert "permission denied" not in message, "the retry's error does not replace it"
    assert "was not changed" not in message, "the disk may well have been changed"
    assert "durably saved" in message, message
    warnings = [line for line in said if "could not be saved" in line]
    assert len(warnings) == 1, f"the failure is said once: {warnings}"


# -- the receipt of a finished turn ----------------------------------------


class _AnsweringPrompt:
    """A page that answers from a script."""

    def __init__(self, reply: str = "the answer") -> None:
        self.reply = reply
        self.sent: list[str] = []

    @property
    def timeout(self) -> float:
        return 30.0

    @property
    def conversation_id(self) -> str | None:
        return "c-1"

    async def send_attempts(
        self,
        messages: Any,
        *,
        deadline: Any = None,
        images: Sequence[str] = (),
    ) -> str:
        self.sent.append(await messages.__anext__())
        return self.reply


def test_a_receipt_that_could_not_be_written_is_a_failure_of_the_turn(
    store: ReceiptStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt is the only record of the request, and it is not there.

    The reply came back and the receipt could not be written. The stderr
    that should have said so is broken, so the warning is lost -- and the
    outcome was the successful one, as if the request had been recorded.
    The outcome says what happened: the reply is the reply, and the state
    of the request is not on the disk (review, round fifteen).
    """

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr(receipts_module, "write_atomic", refuse)

    def broken_say(line: str) -> None:
        raise OSError("the stderr is closed")

    outcome = asyncio.run(
        run_ask(
            AskInput(prompt="hello", request_id="pr-1"),
            AskPorts(prompt=_AnsweringPrompt(), receipts=store, say=broken_say),
        )
    )
    assert outcome.status is RequestStatus.failed, "the state of the request is not durable"
    assert outcome.error is not None
    assert "the request state could not be saved" in outcome.error.message, outcome.error.message
    assert outcome.result == {"text": "the answer"}, "the reply is the reply"
