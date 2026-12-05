"""What the conversation knows about the tab it is looking at.

`Conversation.current_id()` answers one question: which chat is this tab
showing? A browser that timed out, or a run that was cancelled, is not an
answer to that question — and it is not an answer to anything else either.
So those two are raised, and only a tab that really shows no conversation
becomes `None`.

The Rust reference swallows every error here (`current_convo_id` keeps only a
value it could read). This port keeps the two that are fatal elsewhere too.
"""

from __future__ import annotations

import asyncio

import pytest

from chatgpt_use.adapters.browser.conversation import Conversation
from chatgpt_use.domain.errors import AppError, ErrorKind
from chatgpt_use.domain.turn import Deadline


class FakePage:
    """A page whose conversation id is whatever the test says."""

    def __init__(self, convo: str = "chat-1", error: AppError | None = None) -> None:
        self.convo = convo
        self.error = error
        #: The conversations the app's own sidebar was asked to switch to.
        self.in_place_opens: list[str] = []
        #: Whether switching through the sidebar works.
        self.in_place_open = False

    async def convo_id(self, timeout: float) -> str:
        if self.error is not None:
            raise self.error
        return self.convo

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        self.in_place_opens.append(convo_id)
        if self.in_place_open:
            self.convo = convo_id
        return self.in_place_open

    async def composer(self, timeout: float) -> object:
        return None


def _conversation(page: FakePage) -> Conversation:
    return Conversation(page)  # ty: ignore[invalid-argument-type]


def test_a_tab_that_shows_no_conversation_is_none() -> None:
    """The page says nothing: that is a tab with no conversation on it."""
    conversation = _conversation(FakePage(convo=""))

    assert asyncio.run(conversation.current_id(5.0)) is None


def test_a_tab_that_shows_a_conversation_reports_it() -> None:
    conversation = _conversation(FakePage(convo="chat-1"))

    assert asyncio.run(conversation.current_id(5.0)) == "chat-1"


def test_a_browser_that_timed_out_is_not_an_empty_conversation() -> None:
    """A timeout is not evidence: it is raised."""
    page = FakePage(error=AppError(ErrorKind.timeout, "chrome-use eval timed out"))
    conversation = _conversation(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(conversation.current_id(5.0))

    assert caught.value.kind is ErrorKind.timeout


def test_a_cancelled_run_is_not_an_empty_conversation() -> None:
    """A cancellation is raised too."""
    page = FakePage(error=AppError(ErrorKind.cancelled, "chrome-use eval was cancelled"))
    conversation = _conversation(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(conversation.current_id(5.0))

    assert caught.value.kind is ErrorKind.cancelled


def test_a_broken_page_is_not_a_conversation() -> None:
    """A page that could not be read at all shows no conversation."""
    page = FakePage(error=AppError(ErrorKind.error, "the page went away"))
    conversation = _conversation(page)

    assert asyncio.run(conversation.current_id(5.0)) is None


def test_a_timeout_while_verifying_does_not_reconnect() -> None:
    """The check of the tab is what failed, not the tab: the turn must not
    treat it as a drift and steer somewhere else."""
    page = FakePage(error=AppError(ErrorKind.timeout, "chrome-use eval timed out"))
    conversation = _conversation(page)
    conversation.latch("chat-A")

    with pytest.raises(AppError) as caught:
        asyncio.run(conversation.verify(Deadline.in_seconds(30.0)))

    assert caught.value.kind is ErrorKind.timeout
    assert page.in_place_opens == []


def test_latch_calls_callback_only_once() -> None:
    seen: list[str] = []
    conversation = Conversation(FakePage(), on_latch=seen.append)  # ty: ignore[invalid-argument-type]
    conversation.latch("chat-1")
    conversation.latch("chat-1")
    assert seen == ["chat-1"]


def test_latch_rejects_unsafe_conversation_id() -> None:
    from chatgpt_use.infrastructure.conversations import ConversationStoreError

    conversation = _conversation(FakePage())
    with pytest.raises(ConversationStoreError):
        conversation.latch("bad/id")
