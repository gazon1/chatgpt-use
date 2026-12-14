"""The in-place navigation: an optimization that must never outlive a cancel.

`conversation._in_place()` asks the app's own sidebar to switch to a chat,
instead of reloading the page. When that does not work, the caller falls back
to a real navigation — slower, but correct.

A cancellation is not "it did not work". The user asked for the run to stop,
and a second navigation behind their back would drive the browser anyway. A
timeout is the same: the browser never answered, and answering it with
another navigation is not what happened. So both are raised, and only an
ordinary failure falls back.
"""

from __future__ import annotations

import asyncio

import pytest

from chatgpt_use.adapters.browser.conversation import Conversation
from chatgpt_use.domain.errors import AppError, ErrorKind
from chatgpt_use.domain.turn import CloseOutcome, ComposerState, Deadline


class FakePage:
    """A page that can fail its in-place switch in a chosen way."""

    def __init__(self, error: AppError | None = None) -> None:
        self.error = error
        #: The conversations the app's own sidebar was asked to switch to.
        self.in_place_opens: list[str] = []
        #: The fresh chats the app's own sidebar was asked to open.
        self.in_place_new_chats = 0
        #: The URLs the page was navigated to.
        self.navigations: list[str] = []
        #: Whether the page has a composer.
        self.has_composer = True
        #: What the navigation itself fails with, if anything.
        self.open_error: AppError | None = None
        #: How often the browser session was closed.
        self.closed = 0
        #: How often the ONE tab this run owns was closed.
        self.closed_owned = 0

    async def convo_id(self, timeout: float) -> str:
        return "chat-1"

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        self.in_place_opens.append(convo_id)
        if self.error is not None:
            raise self.error
        return False

    async def new_chat_in_place(self, timeout: float) -> bool:
        self.in_place_new_chats += 1
        if self.error is not None:
            raise self.error
        return False

    async def open(self, url: str, timeout: float) -> None:
        self.navigations.append(url)
        if self.open_error is not None:
            raise self.open_error

    async def close(self, timeout: float) -> CloseOutcome:
        self.closed += 1
        return CloseOutcome.closed

    async def close_owned(self, timeout: float) -> CloseOutcome:
        self.closed_owned += 1
        return CloseOutcome.closed

    async def composer(self, timeout: float) -> ComposerState:
        return ComposerState(composer=self.has_composer)


def _conversation(page: FakePage) -> Conversation:
    return Conversation(page)  # ty: ignore[invalid-argument-type]


def test_a_cancelled_reopen_does_not_navigate() -> None:
    """The user stopped the run: the page must not be navigated anyway."""
    page = FakePage(error=AppError(ErrorKind.cancelled, "chrome-use was cancelled"))
    conversation = _conversation(page)
    conversation.latch("chat-A")

    with pytest.raises(AppError) as caught:
        asyncio.run(conversation.reopen_pinned(Deadline.in_seconds(30.0)))

    assert caught.value.kind is ErrorKind.cancelled
    assert page.navigations == []


def test_a_cancelled_fresh_chat_does_not_navigate() -> None:
    """The same for the fresh chat: no navigation behind a cancel."""
    page = FakePage(error=AppError(ErrorKind.cancelled, "chrome-use was cancelled"))
    conversation = _conversation(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(conversation.reopen_fresh(Deadline.in_seconds(30.0)))

    assert caught.value.kind is ErrorKind.cancelled
    assert page.navigations == []


def test_a_timeout_does_not_navigate_either() -> None:
    """A browser that never answered must not be answered with a navigation."""
    page = FakePage(error=AppError(ErrorKind.timeout, "chrome-use eval timed out"))
    conversation = _conversation(page)
    conversation.latch("chat-A")

    with pytest.raises(AppError) as caught:
        asyncio.run(conversation.reopen_pinned(Deadline.in_seconds(30.0)))

    assert caught.value.kind is ErrorKind.timeout
    assert page.navigations == []


def test_an_ordinary_failure_still_falls_back_to_a_navigation() -> None:
    """A plain failure is what the fallback is for: it navigates."""
    page = FakePage(error=AppError(ErrorKind.error, "the sidebar did not answer"))
    conversation = _conversation(page)
    conversation.latch("chat-A")

    asyncio.run(conversation.reopen_pinned(Deadline.in_seconds(30.0)))

    assert page.navigations == ["https://chatgpt.com/c/chat-A"]


def test_a_lost_browser_binding_is_retried_once_and_never_again() -> None:
    """The one case where the URL is opened twice: the browser lost the tab, so
    the first open never loaded a page. The ONE tab this run owns is closed and
    the URL is opened once more — and there is no third attempt, because the
    recovery's budget is ONE navigation."""
    page = FakePage()
    page.open_error = AppError(ErrorKind.error, "the session is gone: driving is gone")
    conversation = _conversation(page)
    conversation.latch("chat-A")

    with pytest.raises(AppError) as caught:
        asyncio.run(conversation.reopen_pinned(Deadline.in_seconds(30.0)))

    assert caught.value.kind is ErrorKind.error
    assert page.closed_owned == 1, "the dead binding was dropped"
    assert page.closed == 0, "the tabs of the session were left alone"
    assert page.navigations == [
        "https://chatgpt.com/c/chat-A",
        "https://chatgpt.com/c/chat-A",
    ], "the lost binding is retried once, not in a loop"
