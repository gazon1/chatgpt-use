"""The page adapter: the DOM probes, and what they are allowed to say.

Two things are guarded here, and both of them used to be unguarded:

- **The parsing.** `ChromeUsePage` is what turns the page's answer into the
  domain's states. The payloads in this file are the ones
  `scripts/dom-fixtures.mjs` produces for each ChatGPT renderer we know of,
  so a probe that changes its shape is caught here.
- **The selectors.** The probes are the Rust reference's, byte for byte, and
  a selector that changes is a selector that silently stops finding the
  composer. The pins below are the Rust suite's own pins
  (`js_probes_target_the_selectors_we_depend_on` and friends).

No test here runs a browser: `chrome-use` is faked, and the answers are the
strings the DOM fixtures produce.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from chatgpt_use.adapters.browser.page import (
    JS_ASSISTANT_COUNT,
    JS_BLOCKING_DIALOG,
    JS_CLEAR_COMPOSER,
    JS_CLICK_STOP,
    JS_COMPOSER,
    JS_CONVO_ID,
    JS_DISMISS_DIALOG,
    JS_DISPATCH_ENTER,
    JS_LAST_ASSISTANT,
    JS_STATE,
    JS_USER_TURNS,
    SEND_BUTTON_SELECTOR,
    ChromeUsePage,
    js_insert_text,
)
from chatgpt_use.domain.errors import AppError, ErrorKind
from chatgpt_use.domain.turn import (
    ChatLoading,
    CloseOutcome,
    ComposerState,
    Fingerprint,
    LoginProbe,
    PageState,
    ReadingKind,
    UserTurns,
)

#: The payloads the DOM fixtures produce, as `chrome-use eval` returns them:
#: the page does `JSON.stringify(value)` and chrome-use prints that string
#: JSON-encoded, so the value is decoded twice.
FIXTURE_CONVO = "11111111-2222-3333-4444-555555555555"

FIXTURE_USER_TURNS = {
    "count": 2,
    "ids": ["t1", "t3"],
    "known": ["t1", "t2", "t3", "t4"],
    "texts": ["q1", "q2"],
}

FIXTURE_STATE = {
    "stop": False,
    "tool_active": False,
    "convo": FIXTURE_CONVO,
    "user_count": 2,
    "assistant_count": 2,
    "limited": False,
    "atext": "a2",
}

FIXTURE_COMPOSER = {"composer": True, "limited": False}

FIXTURE_FINGERPRINT = {"n": 3, "h": 7}

#: The chat-specific temporary limit, as ChatGPT shows it.
CHAT_LIMIT_MESSAGE = "A temporary limit is preventing this chat from loading. Try again later."

#: What chrome-use says when the session lost the tab it was driving.
LOST_TAB = AppError(ErrorKind.error, "the session is gone: driving is gone")


class FakeChrome:
    """A `chrome-use` that answers with the fixtures' payloads."""

    def __init__(
        self,
        payloads: dict[str, Any] | None = None,
        *,
        error: AppError | None = None,
    ) -> None:
        self.payloads = payloads or {}
        self.error = error
        self.seen: list[str] = []

    async def eval(self, js: str, *, timeout: float) -> Any:
        self.seen.append(js)
        for marker, value in self.payloads.items():
            if marker in js:
                return value
        if self.error is not None:
            raise self.error
        raise AssertionError(f"no fixture answers this probe: {js[:80]!r}")

    async def click(self, selector: str, *, timeout: float) -> None:
        return None

    async def press(self, key: str, *, timeout: float, selector: str | None = None) -> None:
        return None

    async def open(self, url: str, *, timeout: float, profile: str | None = None) -> None:
        return None

    async def close_tabs(
        self, *, timeout: float = 15.0, ignore_cancel: bool = False
    ) -> CloseOutcome:
        return CloseOutcome.closed


def _page(**payloads: Any) -> ChromeUsePage:
    return ChromeUsePage(FakeChrome(payloads))  # ty: ignore[invalid-argument-type]


# ---------------------------------------------------------------------------
# The parsing
# ---------------------------------------------------------------------------


def test_the_user_turns_are_read_as_a_count_and_identities() -> None:
    """The submit evidence is a new user turn, so its identity matters.

    Its text matters too: the evidence is bound to the message that was
    sent, and a turn that holds another message is not our prompt.
    """
    page = _page(**{"__cguUserIds": FIXTURE_USER_TURNS})

    turns = asyncio.run(page.user_turns(10.0))

    assert turns == UserTurns(
        count=2,
        ids=("t1", "t3"),
        known=("t1", "t2", "t3", "t4"),
        texts=("q1", "q2"),
    )


def test_the_page_state_is_read_as_it_is_observed() -> None:
    page = _page(**{"atext": FIXTURE_STATE})

    reading = asyncio.run(page.state(10.0))

    assert reading.kind is ReadingKind.ok
    assert reading.state == PageState(
        stop=False,
        tool_active=False,
        convo=FIXTURE_CONVO,
        user_count=2,
        assistant_count=2,
        limited=False,
        atext="a2",
    )


def test_an_unreadable_state_is_no_state() -> None:
    """A page that answers with nothing readable is not a state at all."""
    page = _page(**{"atext": None})

    reading = asyncio.run(page.state(10.0))

    assert reading.kind is ReadingKind.unreadable
    assert reading.state is None


def test_a_lost_tab_is_not_an_unreadable_page() -> None:
    """The channel lost the browser tab it was driving: that is not a quiet
    page, and it wants a different answer than an unreadable one."""
    page = ChromeUsePage(FakeChrome(error=LOST_TAB))  # ty: ignore[invalid-argument-type]

    reading = asyncio.run(page.state(10.0))

    assert reading.kind is ReadingKind.detached
    assert "driving is gone" in reading.detail
    assert reading.state is None


def test_the_chat_load_limit_is_read_as_it_is_shown() -> None:
    """The chat-specific limit is not the account-wide throttle, and issue
    #32 needs the message as it is shown."""
    page = _page(**{"temporary limit": {"loading": True, "message": CHAT_LIMIT_MESSAGE}})

    probe = asyncio.run(page.chat_loading(10.0))

    assert probe == ChatLoading(loading=True, message=CHAT_LIMIT_MESSAGE)


def test_a_chat_that_loads_says_nothing() -> None:
    page = _page(**{"temporary limit": {"loading": False, "message": ""}})

    probe = asyncio.run(page.chat_loading(10.0))

    assert probe == ChatLoading(loading=False, message="")


def test_the_composer_is_read_as_present_or_absent() -> None:
    page = _page(**{"__cguComposer()": FIXTURE_COMPOSER})

    assert asyncio.run(page.composer(10.0)) == ComposerState(composer=True, limited=False)


def test_a_rate_limited_composer_says_so() -> None:
    page = _page(**{"__cguComposer()": {"composer": False, "limited": True}})

    assert asyncio.run(page.composer(10.0)) == ComposerState(composer=False, limited=True)


def test_the_composer_fingerprint_is_the_count_and_the_hash() -> None:
    page = _page(**{"isWs": FIXTURE_FINGERPRINT})

    assert asyncio.run(page.fingerprint(10.0)) == Fingerprint(n=3, h=7)


def test_an_unreadable_fingerprint_is_no_fingerprint() -> None:
    """A fingerprint that could not be read is not a fingerprint — the check
    that uses it has to fail closed."""
    page = _page(**{"isWs": None})

    assert asyncio.run(page.fingerprint(10.0)) is None


def test_the_last_assistant_text_is_read_as_text() -> None:
    page = _page(**{"__cguReplyText()": "a2"})

    assert asyncio.run(page.last_assistant(10.0)) == "a2"


def test_the_conversation_id_is_read_as_a_string() -> None:
    page = _page(**{"location.pathname.match": FIXTURE_CONVO})

    assert asyncio.run(page.convo_id(10.0)) == FIXTURE_CONVO


def test_the_stop_button_reports_whether_it_was_there() -> None:
    page = _page(**{"stop-button": {"clicked": True}})

    assert asyncio.run(page.click_stop(10.0)) is True


def test_the_signed_out_page_is_read_as_a_login() -> None:
    page = _page(**{"login-button": {"login": True, "path": "/auth/login", "title": "ChatGPT"}})

    probe = asyncio.run(page.login(10.0))

    assert probe.login is True
    assert probe.path == "/auth/login"
    assert probe.title == "ChatGPT"


def test_an_unreadable_page_is_not_a_signed_out_page() -> None:
    """A login claim needs positive evidence."""
    page = _page(**{"login-button": None})

    assert asyncio.run(page.login(10.0)) == LoginProbe(readable=False)


def test_a_timeout_while_probing_the_login_page_is_not_swallowed() -> None:
    """A timeout says the browser did not answer, not that the page is
    unreadable — it must not be turned into a quiet "not a login page"."""

    class Failing(FakeChrome):
        async def eval(self, js: str, *, timeout: float) -> Any:
            raise AppError(ErrorKind.timeout, "chrome-use eval timed out after 10.0s")

    page = ChromeUsePage(Failing())  # ty: ignore[invalid-argument-type]

    with pytest.raises(AppError) as caught:
        asyncio.run(page.login(10.0))

    assert caught.value.kind is ErrorKind.timeout


def test_a_cancellation_while_probing_the_login_page_is_not_swallowed() -> None:
    class Failing(FakeChrome):
        async def eval(self, js: str, *, timeout: float) -> Any:
            raise AppError(ErrorKind.cancelled, "chrome-use eval was cancelled and killed")

    page = ChromeUsePage(Failing())  # ty: ignore[invalid-argument-type]

    with pytest.raises(AppError) as caught:
        asyncio.run(page.login(10.0))

    assert caught.value.kind is ErrorKind.cancelled


# ---------------------------------------------------------------------------
# The selectors
# ---------------------------------------------------------------------------


def test_the_send_fallback_is_scoped_to_the_composer_form() -> None:
    """A loose `*=send` selector anywhere on the page could click the wrong
    button, so it is scoped to the form that holds our composer."""
    for part in SEND_BUTTON_SELECTOR.split(", "):
        loose = "*=" in part
        assert not loose or part.startswith("form:has([data-cgu-composer]) "), part
    assert 'button[data-testid="send-button"]' in SEND_BUTTON_SELECTOR
    assert "composer-submit-button" in SEND_BUTTON_SELECTOR
    assert "stop" not in SEND_BUTTON_SELECTOR
    assert "[data-cgu-composer]" in JS_DISPATCH_ENTER


def test_the_probes_target_the_selectors_we_depend_on() -> None:
    assert r"/\/c\/([0-9a-f-]{36})/i" in JS_CONVO_ID
    assert r'[data-message-author-role="${role}"]' in JS_USER_TURNS


def test_the_turn_probes_read_both_renderers() -> None:
    """The newer renderer groups both roles under `[data-turn-key]` and may
    carry no author-role attribute at all; every probe must still see its
    turns."""
    for js in (JS_USER_TURNS, JS_STATE, JS_ASSISTANT_COUNT, JS_LAST_ASSISTANT):
        assert "[data-user-message-bubble]" in js
        assert '[data-conversation-role="assistant"]' in js
        assert '[data-content-search-unit-key$=":${role}"]' in js
    assert "data-turn-id-container" in JS_USER_TURNS
    assert "composer-stop-button" in JS_CLICK_STOP
    assert "composer-stop-button" in JS_STATE


def test_the_rate_limit_probes_match_the_localized_dialogs() -> None:
    for js in (JS_COMPOSER, JS_STATE, JS_DISMISS_DIALOG):
        for phrase in (
            "too many requests",
            "太多请求",
            "リクエストが多すぎます",
            "요청이 너무 많습니다",
        ):
            assert phrase in js, f"{phrase} missing from {js[:40]}"
    # A bare unanchored "ok" would click any button whose label contains it.
    assert "/^(got it|ok|" in JS_DISMISS_DIALOG


def test_the_blocking_dialog_reads_the_visible_one() -> None:
    assert '[role="dialog"]' in JS_BLOCKING_DIALOG
    assert "getClientRects" in JS_BLOCKING_DIALOG


def test_the_insert_uses_the_composer_we_stamped() -> None:
    """The text goes into the composer we stamped, not into any textbox."""
    js = js_insert_text("hello")
    assert "insertText" in js
    assert "hello" in js
    assert "[data-cgu-composer]" in js


def test_clearing_the_composer_empties_the_one_we_stamped() -> None:
    assert "__cguComposer()" in JS_CLEAR_COMPOSER
    assert "execCommand('selectAll')" in JS_CLEAR_COMPOSER


def test_dismissing_the_dialog_only_clicks_the_rate_limit_one() -> None:
    assert "getClientRects" not in JS_DISMISS_DIALOG
    assert '[role="dialog"]' in JS_DISMISS_DIALOG
