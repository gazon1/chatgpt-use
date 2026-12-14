"""Named conversation persistence and reuse (issue #41)."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest

from chatgpt_use.application.channel import Channel, Session, TurnPort
from chatgpt_use.application.requests import AskRequest, ChannelOptions
from chatgpt_use.application.use_cases import Ports
from chatgpt_use.application.use_cases import execute as execute_request
from chatgpt_use.domain.errors import RequestStatus, Submitted
from chatgpt_use.domain.models import ConversationStoreError, ErrorInfo
from chatgpt_use.domain.turn import CloseOutcome, Deadline
from chatgpt_use.infrastructure import atomic
from chatgpt_use.infrastructure.conversations import ConversationStore, validate_conversation_name
from chatgpt_use.infrastructure.filelock import LockTimeoutError
from chatgpt_use.infrastructure.paths import Paths


class FakePrompt:
    def __init__(self, *replies: str, conversation: str | None = "c-new") -> None:
        self.script = list(replies) or ["the answer"]
        self.sent: list[str] = []
        self._conversation = conversation
        self._submitted = False

    @property
    def timeout(self) -> float:
        return 30.0

    @property
    def submitted(self) -> bool:
        """`TurnPort.submitted` is a read-only `bool`: did the prompt reach
        ChatGPT. A settable attribute would not satisfy the protocol, and the
        tests set it directly."""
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
        messages: AsyncIterator[str],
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
    """A session whose turn is scripted.

    `open` below returns this class, and `SessionOpener` promises a `Session`:
    a protocol is invariant in its return type here, so the fakes are annotated
    as the protocol they stand in for rather than as themselves.
    """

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
        self.opens = 0

    async def open(self) -> Session:
        self.opens += 1
        return FakeSession(self.prompt)


class _NoUpgrade:
    """The `upgrade` port for commands that never upgrade.

    `Ports` requires it, and the named-conversation tests exercise `ask`; a
    call here means the test reached a path it did not mean to.
    """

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


def _ports() -> Ports:
    """The real `Ports`, wired for an `ask` that touches no other use case."""
    return Ports(upgrade=_NoUpgrade())  # ty: ignore[invalid-argument-type]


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
    with store.locked("code-review") as convo:
        assert convo.load() is None
        first = convo.ensure("c-1")
        again = convo.ensure("c-1")
    assert first.conversation_id == "c-1"
    assert again.conversation_id == "c-1"
    on_disk = json.loads(store.path("code-review").read_text(encoding="utf-8"))
    assert on_disk == {"name": "code-review", "conversation_id": "c-1"}


def test_a_name_bound_to_another_conversation_is_a_conflict(paths: Paths) -> None:
    """The mapping belongs to whoever wrote it: it is never overwritten."""
    store = ConversationStore(paths)
    with store.locked("code-review") as convo:
        convo.ensure("c-1")
        with pytest.raises(ConversationStoreError):
            convo.ensure("c-2")
    on_disk = json.loads(store.path("code-review").read_text(encoding="utf-8"))
    assert on_disk == {"name": "code-review", "conversation_id": "c-1"}


def test_a_mapping_that_exists_is_not_proof_of_a_durable_write(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that is there is not a write that survived.

    The rename went through and the sync of the directory failed: the
    mapping is on the disk, but its durability was never confirmed. A
    retry that takes the file's existence for a durable write reports a
    success that did not happen -- so the retry confirms the durability
    itself, and fails while the disk still refuses.
    """
    store = ConversationStore(paths)
    real = atomic.fsync_dir

    def refuse(directory: Path) -> None:
        if directory == store.path("code-review").parent:
            raise OSError("the disk refused the sync")
        real(directory)

    monkeypatch.setattr(atomic, "fsync_dir", refuse)
    with store.locked("code-review") as convo:
        with pytest.raises(ConversationStoreError):
            convo.ensure("c-1")
        # The rename left the mapping behind, so the retry finds it -- and
        # the retry must not read that as a durable write.
        with pytest.raises(ConversationStoreError):
            convo.ensure("c-1")

    # When the disk syncs again, the mapping is durable and the retry
    # says so.
    monkeypatch.setattr(atomic, "fsync_dir", real)
    with store.locked("code-review") as convo:
        assert convo.ensure("c-1").conversation_id == "c-1"


def test_conversation_store_rejects_unsafe_name(paths: Paths) -> None:
    store = ConversationStore(paths)
    with pytest.raises(ValueError):
        store.load("../escape")


@pytest.mark.parametrize("name", ["CON", "nul", "COM1", "LPT9"])
def test_conversation_store_rejects_windows_reserved_name(paths: Paths, name: str) -> None:
    with pytest.raises(ValueError):
        validate_conversation_name(name)
    store = ConversationStore(paths)
    with pytest.raises(ValueError):
        store.load(name)


def test_conversation_store_survives_restart(paths: Paths) -> None:
    store = ConversationStore(paths)
    with store.locked("review") as convo:
        convo.ensure("c-42")
    again = ConversationStore(Paths(home=paths.home))
    assert again.load("review").conversation_id == "c-42"  # ty: ignore[missing-union-attribute]


def test_corrupted_mapping_fails_closed(paths: Paths) -> None:
    store = ConversationStore(paths)
    path = store.path("review")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConversationStoreError):
        store.load("review")


def test_corrupted_mapping_is_not_overwritten_by_ask(paths: Paths) -> None:
    store = ConversationStore(paths)
    path = store.path("review")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    def factory(*_a, **_k):
        raise AssertionError("channel must not open when mapping is corrupted")

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert path.read_text(encoding="utf-8") == "{not json"


def test_locked_does_not_mask_body_oserror(paths: Paths) -> None:
    store = ConversationStore(paths)
    with pytest.raises(OSError, match="browser failed"), store.locked("review"):
        raise OSError("browser failed")


def test_lock_uses_command_timeout(paths: Paths) -> None:
    store = ConversationStore(paths)
    seen: list[float | None] = []
    real_locked = store.locked

    @contextmanager
    def capture(name, *, timeout=None):
        seen.append(timeout)
        with real_locked(name, timeout=timeout) as convo:
            yield convo

    store.locked = capture

    def factory(options, *, conversation_id=None, on_latch=None):
        prompt = FakePrompt("ok", conversation="c-first")
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None:
            on_latch("c-first")
        return channel

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review", channel=ChannelOptions(timeout=7)),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert seen == [7.0]


def test_corrupted_mapping_with_missing_name_fails_closed(paths: Paths) -> None:
    store = ConversationStore(paths)
    path = store.path("review")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"conversation_id":"c-1"}', encoding="utf-8")
    with pytest.raises(ConversationStoreError):
        store.load("review")


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        '{"conversation_id":"c-1"}',
        '{"name":"other","conversation_id":"c-1"}',
        '{"name":"review"}',
        '{"name":"review","conversation_id":""}',
        '{"name":"review","conversation_id":"bad/id"}',
        '{"name":"review","conversation_id":"bad?x"}',
        '{"name":"review","conversation_id":"bad#x"}',
    ],
)
def test_invalid_mapping_shape_fails_closed(paths: Paths, payload: str) -> None:
    store = ConversationStore(paths)
    path = store.path("review")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ConversationStoreError):
        store.load("review")


def test_execute_reuses_named_conversation_after_restart(paths: Paths) -> None:
    store = ConversationStore(paths)
    opened: list[str | None] = []

    def factory(options, *, conversation_id=None, on_latch=None):
        opened.append(conversation_id)
        # Every case opens the same FIRST conversation: the id to pin is what
        # `on_latch` reports, and there is one here.
        prompt = FakePrompt("ok", conversation="c-first")
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None:
            on_latch("c-first")
        return channel

    async def run() -> None:
        first = await execute_request(
            AskRequest(prompt="first", conversation="review"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
        assert first.status is RequestStatus.completed
        second = await execute_request(
            AskRequest(prompt="second", conversation="review"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
        assert second.status is RequestStatus.completed

    asyncio.run(run())
    assert opened == [None, "c-first"]
    assert store.load("review").conversation_id == "c-first"  # ty: ignore[missing-union-attribute]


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
            ports=_ports(),
            conversations=store,
        )
        await execute_request(
            AskRequest(prompt="two", conversation="beta"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )

    asyncio.run(run())
    assert opened == [None, None]
    assert store.load("alpha").conversation_id == "c-a"  # ty: ignore[missing-union-attribute]
    assert store.load("beta").conversation_id == "c-b"  # ty: ignore[missing-union-attribute]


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
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert opened == [None]
    assert list(paths.conversations_dir.glob("*.json")) == []


def test_named_ask_latches_id_without_nested_lock_deadlock(paths: Paths) -> None:
    """The on_latch callback runs while the name lock is held.

    Saving the mapping must reuse the same critical section, not take the
    same lock again (POSIX flock deadlocks on a second fd in one process).
    """
    store = ConversationStore(paths)

    def factory(options, *, conversation_id=None, on_latch=None):
        prompt = FakePrompt("ok", conversation="c-first")
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None and conversation_id is None:
            on_latch("c-first")
        return channel

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.completed
    assert store.load("review").conversation_id == "c-first"  # ty: ignore[missing-union-attribute]


def test_busy_name_lock_returns_controlled_error(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ConversationStore(paths)

    @contextmanager
    def busy(_target, *, timeout=None):
        raise LockTimeoutError("busy")
        yield

    monkeypatch.setattr("chatgpt_use.infrastructure.conversations.file_lock", busy)
    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=lambda *a, **k: pytest.fail("channel must not open when lock is busy"),
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.busy
    assert "busy" in (outcome.error.message if outcome.error else "").lower()


def test_save_failure_after_submission_does_not_resend(paths: Paths) -> None:
    store = ConversationStore(paths)
    sent: list[str] = []

    def factory(options, *, conversation_id=None, on_latch=None):
        prompt = FakePrompt("ok", conversation="c-first")

        async def counting(message: str, *, budget: float, images=()):
            sent.append(message)
            prompt.submitted = True
            return "ok"

        prompt.run = counting
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None:
            on_latch("c-first")
        return channel

    real_locked = store.locked

    @contextmanager
    def locked_broken(name, *, timeout=None):
        with real_locked(name, timeout=timeout) as convo:
            orig_ensure = convo.ensure

            class Broken:
                def load(self):
                    return convo.load()

                def ensure(self, cid: str):
                    orig_ensure(cid)
                    raise ConversationStoreError("disk full")

                @property
                def name(self):
                    return convo.name

                @property
                def path(self):
                    return convo.path

            yield Broken()

    store.locked = locked_broken
    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=factory,
            ports=_ports(),
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.yes
    assert "conversation name could not be saved" in outcome.error.message
    assert len(sent) == 1
    assert store.load("review").conversation_id == "c-first"  # ty: ignore[missing-union-attribute]


def test_a_broken_stderr_does_not_hide_the_save_failure(paths: Paths) -> None:
    """A diagnostic that fails does not take the answer of the turn with it.

    The write of the name failed, and the warning about it could not be
    written: the stderr is broken. The warning is a diagnostic, so the
    failure of the write is still reported -- with the submission that
    really happened (review, round thirteen).
    """
    store = ConversationStore(paths)
    sent: list[str] = []

    def factory(options, *, conversation_id=None, on_latch=None):
        prompt = FakePrompt("ok", conversation="c-first")

        async def counting(message: str, *, budget: float, images=()):
            sent.append(message)
            prompt.submitted = True
            return "ok"

        prompt.run = counting
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None:
            on_latch("c-first")
        return channel

    real_locked = store.locked

    @contextmanager
    def locked_broken(name, *, timeout=None):
        with real_locked(name, timeout=timeout) as convo:

            class Broken:
                def load(self):
                    return convo.load()

                def ensure(self, cid: str):
                    raise ConversationStoreError("disk full")

                @property
                def name(self):
                    return convo.name

                @property
                def path(self):
                    return convo.path

            yield Broken()

    store.locked = locked_broken

    def broken_say(line: str) -> None:
        raise OSError("the stderr is closed")

    outcome = asyncio.run(
        execute_request(
            AskRequest(prompt="hello", conversation="review"),
            channel=factory,
            ports=Ports(upgrade=_NoUpgrade(), say=broken_say),  # ty: ignore[invalid-argument-type]
            conversations=store,
        )
    )
    assert outcome.status is RequestStatus.failed
    assert outcome.error is not None
    assert outcome.error.submitted is Submitted.yes
    assert "conversation name could not be saved" in outcome.error.message
    # The prompt was sent once, and it was not sent again because the
    # name could not be saved.
    assert len(sent) == 1


def test_waiting_for_the_name_lock_does_not_block_the_event_loop(paths: Paths) -> None:
    """A request that waits for the name lock must not stop the loop.

    The lock is an OS-level flock: another process may hold it for a while,
    and waiting for it is a blocking wait. It used to happen on the event
    loop, so a second request in the same loop stood still until the first
    one was through — the loop that was serving other requests stopped
    serving them.
    """
    store = ConversationStore(paths)
    holding = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with store.locked("review"):
            holding.set()
            release.wait(10)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert holding.wait(10), "the other holder never took the lock"

    def factory(options, *, conversation_id=None, on_latch=None):
        prompt = FakePrompt("ok", conversation="c-first")
        channel = Channel(surface=FakeSurface(), opener=FakeOpener(prompt), timeout=30.0)
        channel.last_turn = prompt
        if on_latch is not None:
            on_latch("c-first")
        return channel

    async def run() -> tuple[RequestStatus, int]:
        ticks = 0

        async def heartbeat() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        beat = asyncio.create_task(heartbeat())
        try:
            outcome = await execute_request(
                AskRequest(
                    prompt="hello",
                    conversation="review",
                    channel=ChannelOptions(timeout=10),
                ),
                channel=factory,
                ports=_ports(),
                conversations=store,
            )
        finally:
            beat.cancel()
        return outcome.status, ticks

    timer = threading.Timer(0.4, release.set)
    timer.start()
    try:
        status, ticks = asyncio.run(run())
    finally:
        release.set()
        timer.join()
        holder.join(timeout=10)

    assert status is RequestStatus.completed
    assert ticks > 5, "the event loop stood still while the name lock was taken"
