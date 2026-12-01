"""The session connect path: which Chrome it drives, and what it reuses.

An explicit `--profile` is an instruction about WHICH Chrome to drive, so
the tab the session happens to have open must not be reused for it — that
tab may well belong to another profile. The relay mode, on the other hand,
is exactly about reusing whatever tab is there.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from chatgpt_use.adapters.browser import conversation as conversation_module
from chatgpt_use.adapters.browser.conversation import WEB_NEW_CHAT_URL, connect


class FakeChrome:
    """A `chrome-use` that records what it was asked to do."""

    def __init__(self, binary: Any, session: str, *, cancelled: Any = None) -> None:
        self.binary = binary
        self.session = session
        self.calls: list[tuple[Any, ...]] = []

    async def eval(self, js: str, *, timeout: float) -> Any:
        self.calls.append(("eval", js))
        if "__cguComposer" in js:
            return {"composer": True, "limited": False}
        return {"ok": False}

    async def open(self, url: str, *, timeout: float, profile: str | None = None) -> None:
        self.calls.append(("open", url, profile))

    async def close(self) -> None:
        self.calls.append(("close",))

    async def click(self, selector: str, *, timeout: float) -> None:
        self.calls.append(("click", selector))

    async def press(self, key: str, *, timeout: float) -> None:
        self.calls.append(("press", key))

    async def upload(self, paths: Any, *, timeout: float) -> None:
        self.calls.append(("upload", tuple(paths)))


@pytest.fixture
def chromes(monkeypatch: pytest.MonkeyPatch) -> list[FakeChrome]:
    """Every `ChromeUse` the connect path builds."""
    made: list[FakeChrome] = []

    def factory(binary: Any, session: str, *, cancelled: Any = None) -> FakeChrome:
        chrome = FakeChrome(binary, session, cancelled=cancelled)
        made.append(chrome)
        return chrome

    monkeypatch.setattr(conversation_module, "ChromeUse", factory)
    return made


def _connect(profile: str) -> None:
    asyncio.run(
        connect(
            binary="/nonexistent/chrome-use",
            session="session-issue-15",
            profile=profile,
            timeout=30.0,
        )
    )


def test_an_explicit_profile_is_never_served_by_the_reused_tab(chromes: list[FakeChrome]) -> None:
    """The reuse fast path is skipped, and the open carries the profile."""
    _connect("work")

    evals = [call[1] for call in chromes[0].calls if call[0] == "eval"]
    assert not any("new chat" in js for js in evals), "the reused tab was consulted"

    opens = [call for call in chromes[0].calls if call[0] == "open"]
    assert opens == [("open", WEB_NEW_CHAT_URL, "work")]


def test_the_relay_mode_still_reuses_the_open_tab(chromes: list[FakeChrome]) -> None:
    """Without an explicit profile the fast path is the whole point."""
    _connect("relay")

    evals = [call[1] for call in chromes[0].calls if call[0] == "eval"]
    assert any("new chat" in js for js in evals), "the open tab was not reused"

    opens = [call for call in chromes[0].calls if call[0] == "open"]
    assert opens == [("open", WEB_NEW_CHAT_URL, None)]
