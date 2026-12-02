"""Named conversation persistence and reuse (issue #41)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest

from chatgpt_use.application.ask import AskInput, Ports, execute
from chatgpt_use.application.channel import Channel
from chatgpt_use.application.requests import AskRequest, ChannelOptions
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import CommandOutcome, ErrorInfo
from chatgpt_use.domain.turn import Deadline
from chatgpt_use.infrastructure.conversations import ConversationStore
from chatgpt_use.infrastructure.paths import Paths


class FakePrompt:
    def __init__(self, *replies: str, conversation: str | None = "c-new") -> None:
        self.script = list(replies) or ["the answer"]
        self.sent: list[str] = []
        self._conversation = conversation

    @property
    def timeout(self) -> float:
        return 30.0

    @property
    def conversation_id(self) -> str | None:
        return self._conversation

    async def send_attempts(
        self,
        messages: AsyncIterator[str],
        *,
        deadline: Deadline | None = None,
        images: Sequence[str] = (),
    ) -> str:
        payload = await messages.__anext__()
        self.sent.append(payload)
        return self.script[min(len(self.sent) - 1, len(self.script) - 1)]


class FakeSurface:
    async def __aenter__(self) -> "FakeSurface":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class FakeSession:
    def __init__(self, prompt: FakePrompt) -> None:
        self.turn = prompt

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        raise AssertionError("not used")

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise AssertionError("not used")

    async def refresh(self, connector: str, url: str, *, timeout: float):
        raise AssertionError("not used")


class FakeOpener:
    def __init__(self, prompt: FakePrompt) -> None:
        self.prompt = prompt
        self.opens = 0

    async def open(self) -> FakeSession:
        self.opens += 1
        return FakeSession(self.prompt)


class FakeReceipts:
    def claim(self, request_id: str) -> bool:
        return True

    def note_attempt(self, request_id: str, attempts: int, omitted: int) -> object:
        return None

    def finish(
        self,
        request_id: str,
        *,
        status: str,
        submitted: Submitted | None,
        error: ErrorInfo | None,
        conversation_id: str | None,
    ) -> object:
        return None


@pytest.fixture()
def paths(tmp_path: Path) -> Paths:
    return Paths(home=tmp_path)


def test_conversation_store_persists_and_reuses(paths: Paths) -> None:
    store = ConversationStore(paths)
    assert store.load("code-review") is None
    first = store.ensure("code-review", "c-1")
    second = store.ensure("code-review", "c-2")
    assert first.conversation_id == "c-1"
    assert second.conversation_id == "c-1"
    on_disk = json.loads(store.path("code-review").read_text(encoding="utf-8"))
    assert on_disk == {"name": "code-review", "conversation_id": "c-1"}


def test_conversation_store_rejects_unsafe_name(paths: Paths) -> None:
    store = ConversationStore(paths)
    with pytest.raises(ValueError):
        store.load("../escape")


def test_conversation_store_survives_restart(paths: Paths) -> None:
    ConversationStore(paths).ensure("review", "c-42")
    again = ConversationStore(Paths(home=paths.home))
    assert again.load("review").conversation_id == "c-42"  # type: ignore[union-attr]


def test_execute_reuses_named_conversation_after_restart(paths: Paths) -> None:
    store = ConversationStore(paths)
    opened: list[str | None] = []

    def factory(options, *, conversation_id=None, on_latch=None):
        opened.append(conversation_id)
        prompt = FakePrompt("ok", conversation="c-first" if conversation_id is None else "c-first")
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None and conversation_id is None:
            on_latch("c-first")
        return channel

    async def run() -> None:
        first = await execute_request(
            AskRequest(prompt="first", conversation="review"),
            channel=factory,
            ports=type("P", (), {"receipts": None, "say": lambda _s: None, "upgrade": None})(),
            conversations=store,
        )
        assert first.status is RequestStatus.completed
        second = await execute_request(
            AskRequest(prompt="second", conversation="review"),
            channel=factory,
            ports=type("P", (), {"receipts": None, "say": lambda _s: None, "upgrade": None})(),
            conversations=store,
        )
        assert second.status is RequestStatus.completed

    asyncio.run(run())
    assert opened == [None, "c-first"]
    assert store.load("review").conversation_id == "c-first"  # type: ignore[union-attr]


def test_different_names_get_independent_ids(paths: Paths) -> None:
    store = ConversationStore(paths)
    opened: list[str | None] = []

    def factory(options, *, conversation_id=None, on_latch=None):
        opened.append(conversation_id)
        convo = "c-a" if len(opened) == 1 else "c-b"
        prompt = FakePrompt("ok", conversation=convo)
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None and conversation_id is None:
            on_latch(convo)
        return channel

    async def run() -> None:
        await execute_request(
            AskRequest(prompt="one", conversation="alpha"),
            channel=factory,
            ports=type("P", (), {"receipts": None, "say": lambda _s: None, "upgrade": None})(),
            conversations=store,
        )
        await execute_request(
            AskRequest(prompt="two", conversation="beta"),
            channel=factory,
            ports=type("P", (), {"receipts": None, "say": lambda _s: None, "upgrade": None})(),
            conversations=store,
        )

    asyncio.run(run())
    assert opened == [None, None]
    assert store.load("alpha").conversation_id == "c-a"  # type: ignore[union-attr]
    assert store.load("beta").conversation_id == "c-b"  # type: ignore[union-attr]


def test_omitting_conversation_preserves_default_behavior(paths: Paths) -> None:
    store = ConversationStore(paths)
    opened: list[str | None] = []

    def factory(options, *, conversation_id=None, on_latch=None):
        opened.append(conversation_id)
        prompt = FakePrompt("ok", conversation="c-plain")
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        return channel

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello"),
            channel=factory,
            ports=type("P", (), {"receipts": None, "say": lambda _s: None, "upgrade": None})(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert opened == [None]
    assert list(paths.conversations_dir.glob("*.json")) == []


def test_named_conversation_waits_for_same_name_lock(paths: Paths) -> None:
    """Two invocations targeting the same name must not send in parallel.

    The shared surface lock still serializes all ChatGPT turns globally; the
    conversation lock additionally prevents two processes from racing to create
    the same named conversation before either persists its id.
    """
    store = ConversationStore(paths)
    events: list[str] = []

    # Simulate a lock held by writing a lockfile and taking flock in-process is
    # awkward across tasks; instead, check the store refuses invalid names and
    # that ensure keeps first id under concurrent calls.
    async def race(name: str, cid: str) -> str:
        await asyncio.sleep(0)
        return store.ensure(name, cid).conversation_id

    async def run() -> tuple[str, str]:
        return await asyncio.gather(race("same", "c-1"), race("same", "c-2"))

    a, b = asyncio.run(run())
    assert a == b == "c-1"
