"""The tab cleanup: which tab is closed, which is not, and what is proved.

Issue #101 owns the close contract (one exact tab, by handle, proved gone)
and issue #99 owns the policy (a tab is closed only when the ownership is
proven). Nothing here reaches Chrome, chatgpt.com or a live chrome-use
session: the CLI is a fake script in a temporary directory, and the browser
is a fake object.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chatgpt_use.adapters.browser import chrome_use as chrome_use_module
from chatgpt_use.adapters.browser import conversation as conversation_module
from chatgpt_use.adapters.browser.chrome_use import (
    MIN_EXACT_CLOSE_VERSION,
    ChromeUse,
    json_data,
    parse_version,
    version_at_least,
)
from chatgpt_use.adapters.browser.conversation import Connected, Conversation
from chatgpt_use.adapters.browser.page import ChromeUsePage
from chatgpt_use.adapters.browser.session import BrowserOpener, BrowserSession
from chatgpt_use.application import channel as channel_module
from chatgpt_use.application.channel import Channel
from chatgpt_use.application.requests import ChannelOptions
from chatgpt_use.composition import session_for
from chatgpt_use.domain.defaults import DEFAULT_SESSION
from chatgpt_use.domain.enums import CleanupScope
from chatgpt_use.domain.errors import AppError, ErrorKind
from chatgpt_use.domain.turn import CloseOutcome

#: A fake chrome-use: it answers from config.json and records every call.
FAKE_CLI = '''#!/usr/bin/env python3
"""A fake chrome-use: it answers from config.json and records its calls."""
import json
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
config = json.loads((here / "config.json").read_text())
with (here / "calls.log").open("a") as log:
    log.write(json.dumps(sys.argv[1:]) + chr(10))
args = sys.argv[1:]


def _counter(name):
    """How many times this command was asked already."""
    path = here / (name + ".count")
    seen = int(path.read_text()) if path.exists() else 0
    path.write_text(str(seen + 1))
    return seen


if "--version" in args:
    mode = config["version"]
    if mode == "hang":
        import time

        time.sleep(30)
    if mode == "fail":
        sys.stderr.write("the cli is broken" + chr(10))
        raise SystemExit(1)
    print("chrome-use " + mode)
    raise SystemExit(0)
if args[:1] == ["open"]:
    modes = config.get("open", "ok")
    if isinstance(modes, str):
        modes = [modes]
    mode = modes[min(_counter("open"), len(modes) - 1)]
    if mode == "lost":
        sys.stderr.write("the tab this command was driving is gone" + chr(10))
        raise SystemExit(1)
    print(json.dumps({"success": True, "data": {"url": args[1] if len(args) > 1 else ""}}))
    raise SystemExit(0)
if "--json" in args:
    rest = [a for a in args if a != "--json"]
    if rest[:2] == ["tab", "list"]:
        mode = config.get("list", "ok")
        if mode == "not_json":
            print("this is not JSON at all")
            raise SystemExit(0)
        if mode == "no_success":
            print(json.dumps({"data": {"tabs": config["tabs"]}}))
            raise SystemExit(0)
        if mode == "failed":
            print(json.dumps({"success": False, "error": "the session is gone",
                              "data": {"tabs": config["tabs"]}}))
            raise SystemExit(0)
        sequence = config.get("tabs_sequence")
        if sequence:
            tabs = sequence[min(_counter("list"), len(sequence) - 1)]
        else:
            tabs = config["tabs"]
        print(json.dumps({"success": True, "data": {"tabs": tabs}}))
        raise SystemExit(0)
    if rest[:2] == ["tab", "close"]:
        mode = config.get("close", "absent")
        if isinstance(mode, dict):
            mode = mode.get(rest[2], "absent")
        if mode == "fail":
            sys.stderr.write("close incomplete: the tab is still open" + chr(10))
            raise SystemExit(1)
        if mode == "hang":
            import time

            time.sleep(30)
        if mode == "failed_envelope":
            print(json.dumps({"success": False, "error": "the tab is still open",
                              "data": {"tabId": rest[2], "verifiedAbsent": True}}))
            raise SystemExit(0)
        if mode == "no_success":
            print(json.dumps({"data": {"tabId": rest[2], "verifiedAbsent": True}}))
            raise SystemExit(0)
        if mode == "not_json":
            print("this is not JSON at all")
            raise SystemExit(0)
        data = {"tabId": rest[2], "closed": True, "verifiedAbsent": mode == "absent"}
        print(json.dumps({"success": True, "data": data}))
        raise SystemExit(0)
print(json.dumps({"success": False, "error": "unknown command"}))
raise SystemExit(2)
'''


def _cli(tmp_path: Path, **config: Any) -> Path:
    """The fake CLI, with its script and its answers."""
    (tmp_path / "config.json").write_text(json.dumps(config))
    binary = tmp_path / "chrome-use"
    binary.write_text(FAKE_CLI)
    binary.chmod(0o755)
    return binary


def _calls(tmp_path: Path) -> list[list[str]]:
    """Every call the fake CLI was asked for, in order."""
    log = tmp_path / "calls.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines() if line.strip()]


def _tab(tab_id: str, ownership: str | None) -> dict[str, Any]:
    """One row of a tab list."""
    row: dict[str, Any] = {"tabId": tab_id, "title": "ChatGPT", "url": "https://chatgpt.com/"}
    if ownership is not None:
        row["ownership"] = ownership
    return row


# ---------------------------------------------------------------------------
# The version gate
# ---------------------------------------------------------------------------


def test_the_version_is_read_out_of_whatever_the_cli_printed() -> None:
    assert parse_version("chrome-use 1.5.310") == (1, 5, 310)
    assert parse_version("no version at all") is None


def test_a_cli_that_cannot_say_its_version_is_not_trusted() -> None:
    """A CLI that cannot say what it is is not a CLI whose contract is known."""
    assert version_at_least("chrome-use 1.5.184", MIN_EXACT_CLOSE_VERSION) is True
    assert version_at_least("chrome-use 1.5.310", MIN_EXACT_CLOSE_VERSION) is True
    assert version_at_least("chrome-use 1.5.183", MIN_EXACT_CLOSE_VERSION) is False
    assert version_at_least("chrome-use", MIN_EXACT_CLOSE_VERSION) is False


def test_the_minimum_version_is_the_one_that_proves_a_close() -> None:
    """The gate is a release, not a mood: 1.5.184 is where the CLI learned to
    name the owner of a tab and to read a closed tab back."""
    assert MIN_EXACT_CLOSE_VERSION == "1.5.184"


def test_a_cli_that_reports_no_version_at_all_is_not_trusted(tmp_path: Path) -> None:
    """No version at all is a missing capability, not a failure: the CLI
    cannot be trusted with a tab, and nothing is closed."""
    chrome = ChromeUse(
        _cli(tmp_path, version="none", tabs=[_tab("t1", "created")]), "private", exclusive=True
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.unsupported
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_version_probe_that_times_out_is_a_timeout(tmp_path: Path) -> None:
    """A probe that ran out of time is a timeout, not a missing
    capability: the two are different facts about the CLI."""
    chrome = ChromeUse(
        _cli(tmp_path, version="hang", tabs=[_tab("t1", "created")]), "private", exclusive=True
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=2))

    assert outcome is CloseOutcome.timeout
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_version_probe_that_fails_is_a_failure(tmp_path: Path) -> None:
    """A CLI that could not even be asked is a failure, not a missing
    capability: the cleanup does not pretend the CLI is too old."""
    chrome = ChromeUse(
        _cli(tmp_path, version="fail", tabs=[_tab("t1", "created")]), "private", exclusive=True
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.failed
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


# ---------------------------------------------------------------------------
# The close itself
# ---------------------------------------------------------------------------


def test_the_close_uses_the_exact_handle_of_the_tab_it_created(tmp_path: Path) -> None:
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")]), "private", exclusive=True
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.closed
    calls = _calls(tmp_path)
    assert next(call[:3] for call in calls if call[0] == "--json") == ["--json", "tab", "list"]
    assert ["--json", "tab", "close", "t1"] in [call[:4] for call in calls]


def test_the_session_wide_close_is_never_called(tmp_path: Path) -> None:
    """The bare close ends the whole session and every tab it created: it is
    not a close of one tab, and it is never called from here."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")]), "private", exclusive=True
    )

    asyncio.run(chrome.close_tabs(timeout=20))

    assert [call for call in _calls(tmp_path) if "close" in call and "tab" not in call] == []


def test_only_the_tabs_the_cli_proves_are_ours_are_closed(tmp_path: Path) -> None:
    """A tab the session only adopted, or one that belongs to the user, is
    not ours: it is left alone."""
    chrome = ChromeUse(
        _cli(
            tmp_path,
            version="1.5.310",
            tabs=[_tab("t1", "created"), _tab("t2", "adopted"), _tab("t3", "foreign")],
        ),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.closed
    closed = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closed == ["t1"]


def test_a_tab_nobody_can_be_attributed_to_is_left_alone(tmp_path: Path) -> None:
    """A browser chrome-use launched itself reports no ownership at all: a tab
    nobody can prove is ours is not closed, and the cleanup does not claim it
    is gone."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", None)]), "private", exclusive=True
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_close_the_cli_cannot_prove_is_reported_as_open(tmp_path: Path) -> None:
    """An exit-0 reply without the proof is not a closed tab."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")], close="unverified"),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.open


def test_a_failing_close_is_reported_as_a_failure(tmp_path: Path) -> None:
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")], close="fail"),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.failed


def test_a_close_that_runs_out_of_time_is_a_timeout(tmp_path: Path) -> None:
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")], close="hang"),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=3))

    assert outcome is CloseOutcome.timeout


def test_an_old_cli_is_not_asked_to_close_anything(tmp_path: Path) -> None:
    """A CLI that cannot prove a close is not asked to make one: nothing is
    closed and the answer says the capability is missing."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.183", tabs=[_tab("t1", "created")]), "private", exclusive=True
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.unsupported
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_session_without_tabs_is_already_closed(tmp_path: Path) -> None:
    """Closing twice is safe: the second attempt has nothing to close."""
    chrome = ChromeUse(_cli(tmp_path, version="1.5.310", tabs=[]), "private", exclusive=True)

    assert asyncio.run(chrome.close_tabs(timeout=20)) is CloseOutcome.closed
    assert asyncio.run(chrome.close_tabs(timeout=20)) is CloseOutcome.closed


def test_the_cleanup_runs_without_the_cancellation_marker(tmp_path: Path) -> None:
    """A cleanup the cancellation kills half-way is not a cleanup."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")]), "private", exclusive=True
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20, ignore_cancel=True))

    assert outcome is CloseOutcome.closed


# ---------------------------------------------------------------------------
# The budget of the cleanup
# ---------------------------------------------------------------------------


class _CallClock:
    """A clock that moves on when the fake CLI is called.

    The cleanup's budget is spent by the subprocesses it launches, so the
    clock counts them. The test can then say "the second close must not
    happen" without sleeping, and without depending on how often the code
    reads the clock.
    """

    def __init__(self, log: Path, step: float) -> None:
        self.log = log
        self.step = step

    def monotonic(self) -> float:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return self.step * len([line for line in lines if line.strip()])


def test_the_close_stops_when_the_shared_budget_is_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One budget for the whole cleanup: when it is spent, no new command is
    started, and the tab that was not closed is not claimed."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created"), _tab("t2", "created")]),
        "private",
        exclusive=True,
    )
    clock = _CallClock(tmp_path / "calls.log", step=4.0)
    monkeypatch.setattr(chrome_use_module, "time", SimpleNamespace(monotonic=clock.monotonic))

    outcome = asyncio.run(chrome.close_tabs(timeout=10.0))

    assert outcome is CloseOutcome.timeout
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t1"]


# ---------------------------------------------------------------------------
# The ownership of every row
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "row",
    [
        pytest.param("not a row", id="not-an-object"),
        pytest.param({"tabId": "t1"}, id="no-ownership"),
        pytest.param({"tabId": "t1", "ownership": "unknown"}, id="unknown-ownership"),
        pytest.param({"ownership": "created"}, id="created-without-a-handle"),
        pytest.param({"tabId": "", "ownership": "created"}, id="created-with-an-empty-handle"),
        pytest.param({"tabId": 7, "ownership": "created"}, id="created-without-a-name"),
    ],
)
def test_a_row_the_cli_cannot_be_read_is_never_a_closed_tab(tmp_path: Path, row: Any) -> None:
    """A row nobody can attribute to anyone is not a tab we may close, and
    the cleanup does not claim that it is gone."""
    chrome = ChromeUse(_cli(tmp_path, version="1.5.310", tabs=[row]), "private", exclusive=True)

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_proven_tab_is_closed_even_when_another_row_cannot_be_read(tmp_path: Path) -> None:
    """The tabs whose ownership is proven are closed; the one that cannot
    be read keeps the answer from being a closed tab."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created"), {"tabId": "t2"}]),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.open
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t1"]


def test_the_closes_report_the_worst_outcome(tmp_path: Path) -> None:
    """The worst of the closes is the answer: a later, milder close does
    not make a failed one go away."""
    chrome = ChromeUse(
        _cli(
            tmp_path,
            version="1.5.310",
            tabs=[_tab("t1", "created"), _tab("t2", "created")],
            close={"t1": "fail", "t2": "unverified"},
        ),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.failed


# ---------------------------------------------------------------------------
# The policy: who may close a tab, and when
# ---------------------------------------------------------------------------


class FakeSurface:
    """A lock that remembers whether it was held."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0
        self.held = False

    async def __aenter__(self) -> FakeSurface:
        self.entered += 1
        self.held = True
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.exited += 1
        self.held = False


class FakeTurn:
    """A turn that answers from a script."""

    def __init__(
        self,
        reply: str = "the reply",
        *,
        error: BaseException | None = None,
        started: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
        block_on: int = 1,
    ) -> None:
        self.reply = reply
        self.error = error
        self.messages: list[str] = []
        #: When the turn says it started, and what it waits for. The turn
        #: blocks on the `block_on`-th call only.
        self.started = started
        self.release = release
        self.block_on = block_on
        self.calls = 0

    @property
    def submitted(self) -> bool:
        return False

    @property
    def conversation_id(self) -> str | None:
        return None

    async def run(self, message: str, *, budget: float, images: Any = ()) -> str:
        self.messages.append(message)
        self.calls += 1
        if self.started is not None and self.calls == self.block_on:
            self.started.set()
            if self.release is not None:
                await self.release.wait()
        if self.error is not None:
            raise self.error
        return self.reply


class FakeSession:
    """A live window: a turn, and a tab that may be closed."""

    def __init__(
        self,
        turn: FakeTurn,
        surface: FakeSurface,
        *,
        error: BaseException | None = None,
        closing: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ):
        self.turn = turn
        self.surface = surface
        self.error = error
        #: Every close, and whether the lock was held while it ran.
        self.closed: list[bool] = []
        #: When the close says it started, and what it waits for.
        self.closing = closing
        self.release = release
        #: Whether the close was cut off instead of finishing.
        self.close_cancelled = False
        #: Whether the lock was still held when the close was over.
        self.held_at_end: list[bool] = []

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        raise AssertionError("not used")

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise AssertionError("not used")

    async def refresh(self, connector: str, url: str, *, timeout: float):
        raise AssertionError("not used")

    async def set_title(self, title: str, *, timeout: float) -> bool:
        raise AssertionError("not used")

    async def close(self, *, timeout: float) -> CloseOutcome:
        self.closed.append(self.surface.held)
        if self.closing is not None:
            self.closing.set()
        if self.release is not None:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.close_cancelled = True
                raise
        self.held_at_end.append(self.surface.held)
        if self.error is not None:
            raise self.error
        return CloseOutcome.closed


class FakeOpener:
    """What opens the session."""

    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.opened = 0

    async def open(self) -> FakeSession:
        self.opened += 1
        return self.session


def _channel(
    *, cleanup: CleanupScope = CleanupScope.off, close_error: BaseException | None = None
) -> tuple[Channel, FakeSurface, FakeSession]:
    surface = FakeSurface()
    turn = FakeTurn()
    session = FakeSession(turn, surface, error=close_error)
    channel = Channel(
        surface=surface,
        opener=FakeOpener(session),
        timeout=30.0,
        cleanup=cleanup,
    )
    return channel, surface, session


def test_the_shared_session_is_never_closed_by_default() -> None:
    """The shared session may be in use by another process: nothing closes it
    unless the run asked for it."""
    channel, _, session = _channel()

    asyncio.run(channel.send("hello"))

    assert session.closed == []


def test_the_shared_session_stays_the_default_without_the_flag() -> None:
    assert session_for(ChannelOptions()) == DEFAULT_SESSION


def test_a_run_that_may_close_its_tab_gets_a_session_of_its_own() -> None:
    """A name nobody else can be using is what makes the ownership provable."""
    options = ChannelOptions(cleanup=CleanupScope.request)

    first = session_for(options)
    second = session_for(options)

    assert first.startswith("chatgpt-use-")
    assert first != second
    assert first != DEFAULT_SESSION


def test_a_named_session_is_refused_when_the_tab_would_be_closed() -> None:
    """A name the user chose may be shared with another agent, so it is never
    closed behind its back."""
    options = ChannelOptions(session="other-tab", session_named=True, cleanup=CleanupScope.request)

    with pytest.raises(AppError) as caught:
        session_for(options)

    assert caught.value.kind is ErrorKind.error
    assert "--close-tab" in caught.value.message


def test_the_tab_is_closed_when_the_request_is_done() -> None:
    channel, _, session = _channel(cleanup=CleanupScope.request)

    assert asyncio.run(channel.send("hello")) == "the reply"
    assert len(session.closed) == 1


def test_the_lock_is_held_until_the_tab_is_closed() -> None:
    """Another run must not slip in between the close and the release."""
    channel, _, session = _channel(cleanup=CleanupScope.request)

    asyncio.run(channel.send("hello"))

    assert session.closed == [True]


def test_a_hold_closes_the_tab_once_and_not_between_its_turns() -> None:
    """A multi-turn workflow keeps one tab for all its turns and closes it
    when it is done."""
    channel, _, session = _channel(cleanup=CleanupScope.request)

    async def workflow() -> None:
        async with channel.hold() as held:
            await held.turn.run("first", budget=10.0)
            await held.turn.run("second", budget=10.0)
            assert session.closed == []

    asyncio.run(workflow())

    assert len(session.closed) == 1


def test_a_cleanup_that_fails_does_not_replace_the_answer() -> None:
    channel, _, session = _channel(
        cleanup=CleanupScope.request, close_error=RuntimeError("the tab is stuck")
    )

    assert asyncio.run(channel.send("hello")) == "the reply"
    assert len(session.closed) == 1


def test_a_cleanup_that_fails_does_not_replace_the_failure() -> None:
    """The work failed and the cleanup failed too: the work's failure is the
    one the caller has to hear."""
    turn = FakeTurn(error=AppError(ErrorKind.error, "the composer was gone"))
    surface = FakeSurface()
    session = FakeSession(turn, surface, error=RuntimeError("the tab is stuck"))
    channel = Channel(
        surface=surface,
        opener=FakeOpener(session),
        timeout=30.0,
        cleanup=CleanupScope.request,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.not_submitted
    assert len(session.closed) == 1


def test_a_long_lived_host_keeps_its_tab_while_it_serves() -> None:
    """A server closes its tab when it stops, never between two requests."""
    channel, _, session = _channel(cleanup=CleanupScope.shutdown)

    asyncio.run(channel.send("hello"))
    assert session.closed == []

    asyncio.run(channel.close())
    assert len(session.closed) == 1


# ---------------------------------------------------------------------------
# The whole chain: Channel → BrowserSession → ChromeUsePage → ChromeUse
# ---------------------------------------------------------------------------


class _ChainSession:
    """A session whose close is the real chain, and whose turn is a fake.

    The close is what the chain has to prove: the application asks a session
    to close, the session asks the page, the page asks the CLI, and the CLI
    says which tab it closed.
    """

    def __init__(self, session: BrowserSession, turn: FakeTurn) -> None:
        self._session = session
        self.turn = turn

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        raise AssertionError("not used")

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise AssertionError("not used")

    async def refresh(self, connector: str, url: str, *, timeout: float):
        raise AssertionError("not used")

    async def set_title(self, title: str, *, timeout: float) -> bool:
        raise AssertionError("not used")

    async def close(self, *, timeout: float) -> CloseOutcome:
        return await self._session.close(timeout=timeout)


def _chain(tmp_path: Path) -> tuple[Channel, FakeSurface, _ChainSession]:
    """A channel whose close runs the real chain, down to the fake CLI."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")]),
        "private",
        exclusive=True,
    )
    page = ChromeUsePage(chrome)
    session = BrowserSession(Connected(chrome=chrome, page=page, conversation=Conversation(page)))
    chain = _ChainSession(session, FakeTurn())
    surface = FakeSurface()
    channel = Channel(
        surface=surface,
        opener=FakeOpener(chain),  # ty: ignore[invalid-argument-type]
        timeout=30.0,
        cleanup=CleanupScope.request,
    )
    return channel, surface, chain


def test_the_whole_chain_closes_the_tab_it_created(tmp_path: Path) -> None:
    """From the channel down to the CLI: one request, one exact close."""
    channel, _, _ = _chain(tmp_path)

    assert asyncio.run(channel.send("hello")) == "the reply"

    closes = [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert [call[3] for call in closes] == ["t1"]


def test_the_whole_chain_closes_the_tab_once_for_a_whole_workflow(tmp_path: Path) -> None:
    """A multi-turn workflow keeps one tab for all its turns and closes it
    when it is done."""
    channel, _, _ = _chain(tmp_path)

    async def workflow() -> None:
        async with channel.hold() as held:
            await held.turn.run("first", budget=10.0)
            await held.turn.run("second", budget=10.0)
            closed = [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
            assert closed == []

    asyncio.run(workflow())

    closes = [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert [call[3] for call in closes] == ["t1"]


def test_the_whole_chain_closes_the_tab_when_the_server_stops(tmp_path: Path) -> None:
    """A server keeps its tab while it serves and closes it when it stops."""
    channel, _, _ = _chain(tmp_path)
    channel.cleanup = CleanupScope.shutdown

    asyncio.run(channel.send("hello"))
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []

    asyncio.run(channel.close())

    closes = [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert [call[3] for call in closes] == ["t1"]


# ---------------------------------------------------------------------------
# The tab of the run, and the tabs of the session
#
# The `created` mark the CLI puts on a tab speaks for the SESSION: a session
# may be shared, and another consumer of it has tabs of its own. So the
# difference between two of the session's tab lists is proof of a RUN's tab
# only in a session of the run's own — one whose name was made for it, that
# nobody else can be using. In a session another consumer may be using, the
# very same difference may hold a tab of THEIRS, and the run claims nothing.
# ---------------------------------------------------------------------------


def _shared(tmp_path: Path, **config: Any) -> ChromeUse:
    """A ChromeUse on the shared session, with the fake CLI behind it."""
    config.setdefault("version", "1.5.310")
    return ChromeUse(_cli(tmp_path, **config), DEFAULT_SESSION)


def _own(tmp_path: Path, **config: Any) -> ChromeUse:
    """A ChromeUse on a session of this run's own, with the fake CLI behind it."""
    config.setdefault("version", "1.5.310")
    return ChromeUse(_cli(tmp_path, **config), "chatgpt-use-private", exclusive=True)


def test_a_tab_of_another_consumer_is_never_closed(tmp_path: Path) -> None:
    """A tab of another consumer appeared between the two tab lists.

    The difference between the lists is not proof that THIS run created
    that tab: another process may have created it while the open was
    running. The session is shared, so nothing is claimed — and nothing is
    closed.
    """
    chrome = _shared(
        tmp_path,
        tabs_sequence=[
            [_tab("t-other", "created")],
            [_tab("t-other", "created"), _tab("t-foreign", "created")],
        ],
    )
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    outcome = asyncio.run(chrome.close_owned(timeout=20))

    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_session_of_its_own_closes_the_tab_it_opened(tmp_path: Path) -> None:
    """A session of the run's own: the tab that appeared is the run's.

    Nobody else can be in this session, so the difference between the two
    tab lists is proof — and the recovery of a lost binding closes exactly
    that tab.
    """
    chrome = _own(tmp_path, tabs_sequence=[[], [_tab("t-ours", "created")]])
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    outcome = asyncio.run(chrome.close_owned(timeout=20))

    assert outcome is CloseOutcome.closed
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t-ours"]


def test_a_repeated_open_keeps_the_tab_it_already_proved(tmp_path: Path) -> None:
    """The second open reused the tab the first one created.

    Nothing appeared, so nothing new is claimed — and the tab the run
    already proved is still proved.
    """
    chrome = _own(
        tmp_path,
        tabs_sequence=[
            [],
            [_tab("t-ours", "created")],
            [_tab("t-ours", "created")],
            [_tab("t-ours", "created")],
        ],
    )
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    assert chrome.tab_handle == "t-ours"
    outcome = asyncio.run(chrome.close_owned(timeout=20))
    assert outcome is CloseOutcome.closed
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t-ours"]


def test_an_open_that_creates_no_tab_claims_none(tmp_path: Path) -> None:
    """The open reused a tab instead of creating one.

    Nothing appeared between the two lists, so nothing is claimed: a tab
    this run cannot name is a tab this run may not close.
    """
    chrome = _own(
        tmp_path,
        tabs_sequence=[[_tab("t-ours", "created")], [_tab("t-ours", "created")]],
    )
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    assert chrome.tab_handle is None
    outcome = asyncio.run(chrome.close_owned(timeout=20))
    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_tab_list_that_cannot_be_read_claims_nothing(tmp_path: Path) -> None:
    """A list that failed proves nothing about which tab is new."""
    chrome = _own(tmp_path, list="failed", tabs=[_tab("t-ours", "created")])
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    assert chrome.tab_handle is None
    outcome = asyncio.run(chrome.close_owned(timeout=20))
    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_proved_handle_survives_a_list_that_cannot_be_read(tmp_path: Path) -> None:
    """What the run already proved stays proved.

    A list that cannot be read says nothing new, and a proof is not
    withdrawn by silence.
    """
    chrome = _own(tmp_path, list="failed")
    chrome.tab_handle = "t-ours"
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    assert chrome.tab_handle == "t-ours"


def test_a_shared_session_is_never_swept(tmp_path: Path) -> None:
    """The session of another consumer is not swept.

    However the CLI marks its tabs, they may be theirs: the session is not
    the run's, so nothing is closed.
    """
    chrome = _shared(tmp_path, tabs=[_tab("t-other", "created")])

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_run_that_cannot_name_its_tab_closes_nothing(tmp_path: Path) -> None:
    """An open that created no tab names none.

    The tab in the session belongs to somebody else, and a tab this run
    cannot name is a tab this run may not close.
    """
    chrome = _shared(tmp_path, tabs=[_tab("t-other", "created")])
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    outcome = asyncio.run(chrome.close_owned(timeout=20))

    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_the_tab_of_the_run_is_not_closed_twice(tmp_path: Path) -> None:
    """A tab that was closed is not closed again."""
    chrome = _own(tmp_path, tabs_sequence=[[], [_tab("t-ours", "created")]])
    asyncio.run(chrome.open("https://chatgpt.com/", timeout=20))

    assert asyncio.run(chrome.close_owned(timeout=20)) is CloseOutcome.closed
    assert asyncio.run(chrome.close_owned(timeout=20)) is CloseOutcome.open
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t-ours"]


def test_a_failed_close_of_the_owned_tab_is_not_tried_again(tmp_path: Path) -> None:
    """A close that failed is not run again.

    The state of the tab after a failed close is unknown, and an unknown
    state is not a reason to close it again: the run opens a fresh tab
    instead.
    """
    chrome = _own(tmp_path, tabs=[_tab("t-ours", "created")], close="fail")
    chrome.tab_handle = "t-ours"

    assert asyncio.run(chrome.close_owned(timeout=20)) is CloseOutcome.failed
    assert asyncio.run(chrome.close_owned(timeout=20)) is CloseOutcome.open
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t-ours"]


def test_a_close_that_ran_out_of_time_is_not_tried_again(tmp_path: Path) -> None:
    """A close that was cut off counts as tried too."""
    chrome = _own(tmp_path, tabs=[_tab("t-ours", "created")], close="hang")
    chrome.tab_handle = "t-ours"

    assert asyncio.run(chrome.close_owned(timeout=3)) is CloseOutcome.timeout
    assert asyncio.run(chrome.close_owned(timeout=20)) is CloseOutcome.open
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t-ours"]


def test_a_private_session_still_cleans_every_tab_it_created(tmp_path: Path) -> None:
    """The cleanup of a session of its own still closes all of its tabs.

    A private session belongs to the run alone, so every tab it created is
    the run's to close — one handle each, and nothing else.
    """
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created"), _tab("t2", "created")]),
        "chatgpt-use-private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.closed
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t1", "t2"]


def test_the_page_closes_the_tab_of_the_run_and_not_the_session(tmp_path: Path) -> None:
    """The chain from the page down to the CLI: one exact tab."""
    page = ChromeUsePage(
        _own(
            tmp_path,
            tabs_sequence=[
                [_tab("t-other", "created")],
                [_tab("t-other", "created"), _tab("t-ours", "created")],
            ],
        )
    )
    asyncio.run(page.open("https://chatgpt.com/", 20.0))

    outcome = asyncio.run(page.close_owned(20.0))

    assert outcome is CloseOutcome.closed
    closes = [call[3] for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]]
    assert closes == ["t-ours"]


def test_a_cancelled_recovery_is_not_swallowed(tmp_path: Path) -> None:
    """The recovery of a lost binding is part of the work.

    A cancellation that reaches it travels on: it is not swallowed into a
    close that failed, and it does not close anything.
    """
    chrome = ChromeUse(
        # The close hangs, so the cancel marker reaches a command that is
        # still running — and not a command that finished before the first
        # poll of the marker.
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")], close="hang"),
        DEFAULT_SESSION,
        cancelled=lambda: True,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(chrome.close_tab("t1", timeout=20))

    assert caught.value.kind is ErrorKind.cancelled


def test_a_cancelled_close_of_the_owned_tab_is_not_swallowed(tmp_path: Path) -> None:
    """The same holds for the close of the run's own tab."""
    chrome = ChromeUse(
        # The probe hangs, so the cancellation lands on the command that is
        # running rather than on one that is already over.
        _cli(tmp_path, version="hang", tabs=[_tab("t1", "created")]),
        DEFAULT_SESSION,
        cancelled=lambda: True,
    )
    chrome.tab_handle = "t1"

    with pytest.raises(AppError) as caught:
        asyncio.run(chrome.close_owned(timeout=20))

    assert caught.value.kind is ErrorKind.cancelled
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_cancelled_close_does_not_close_the_tab_again(tmp_path: Path) -> None:
    """A close that was cut off is not run again."""
    chrome = ChromeUse(
        _cli(tmp_path, version="hang", tabs=[_tab("t1", "created")]),
        DEFAULT_SESSION,
        cancelled=lambda: True,
    )
    chrome.tab_handle = "t1"

    with pytest.raises(AppError):
        asyncio.run(chrome.close_owned(timeout=20))
    outcome = asyncio.run(chrome.close_owned(timeout=20))

    assert outcome is CloseOutcome.open
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


# ---------------------------------------------------------------------------
# The JSON envelope is the answer
#
# The CLI answers `{success, data, error}`. A reply that says it failed is
# not a reply with data in it: `verifiedAbsent` inside a failed envelope
# proves nothing at all.
# ---------------------------------------------------------------------------


def test_a_failed_envelope_has_no_data_to_read() -> None:
    with pytest.raises(AppError):
        json_data('{"success": false, "data": {"verifiedAbsent": true}}')


def test_an_envelope_without_a_success_is_not_a_success() -> None:
    with pytest.raises(AppError):
        json_data('{"data": {"verifiedAbsent": true}}')


def test_a_reply_that_is_not_json_has_no_data_to_read() -> None:
    with pytest.raises(AppError):
        json_data("this is not JSON at all")


@pytest.mark.parametrize("mode", ["failed_envelope", "no_success", "not_json"])
def test_a_reply_that_does_not_say_it_succeeded_is_not_a_closed_tab(
    tmp_path: Path, mode: str
) -> None:
    """The proof of a close lives in the envelope as much as in the data."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")], close=mode),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.failed


@pytest.mark.parametrize("mode", ["failed", "no_success", "not_json"])
def test_a_tab_list_that_does_not_say_it_succeeded_is_a_failure(tmp_path: Path, mode: str) -> None:
    """A list that failed is a failure: nothing is closed and nothing is
    claimed."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")], list=mode),
        "private",
        exclusive=True,
    )

    outcome = asyncio.run(chrome.close_tabs(timeout=20))

    assert outcome is CloseOutcome.failed
    assert [call for call in _calls(tmp_path) if call[:3] == ["--json", "tab", "close"]] == []


def test_a_failed_envelope_never_closes_the_tab_of_the_run(tmp_path: Path) -> None:
    """The recovery of a lost binding is bound by the same envelope."""
    chrome = ChromeUse(
        _cli(tmp_path, version="1.5.310", tabs=[_tab("t1", "created")], close="failed_envelope"),
        DEFAULT_SESSION,
    )
    chrome.tab_handle = "t1"

    outcome = asyncio.run(chrome.close_owned(timeout=20))

    assert outcome is CloseOutcome.failed


# ---------------------------------------------------------------------------
# The cancellation contract of the cleanup
#
# The cleanup is best-effort: it never replaces the answer of the work it
# follows. That is true for a failure, for a cancellation of the work, and
# for a cancellation that arrives while the cleanup itself runs. These tests
# pin all three down, with events rather than with sleeps: every one of them
# waits for the fake to say where it is.
# ---------------------------------------------------------------------------


def test_a_cancelled_request_stays_cancelled() -> None:
    """A cancelled request is not turned into an answer.

    The cancellation keeps travelling, and the cleanup that follows it on
    the way out does not swallow it: exactly one close is attempted, and it
    happens while the lock is still held.
    """

    async def scenario() -> tuple[bool, int, list[bool], int]:
        started = asyncio.Event()
        release = asyncio.Event()
        surface = FakeSurface()
        turn = FakeTurn(started=started, release=release)
        session = FakeSession(turn, surface)
        channel = Channel(
            surface=surface,
            opener=FakeOpener(session),
            timeout=30.0,
            cleanup=CleanupScope.request,
        )

        task = asyncio.ensure_future(channel.send("hello"))
        await asyncio.wait_for(started.wait(), 5.0)
        task.cancel()
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        finally:
            release.set()
        return cancelled, len(session.closed), session.closed, surface.exited

    cancelled, closes, held, exited = asyncio.run(scenario())

    assert cancelled is True
    assert closes == 1
    assert held == [True]
    assert exited == 1


def test_a_cancellation_during_the_cleanup_keeps_the_answer() -> None:
    """The work is done and the answer is in hand.

    A cancellation that arrives while the tab is being closed does not take
    the answer away, and the close is not attempted a second time.
    """

    async def scenario() -> tuple[str | None, int, int]:
        closing = asyncio.Event()
        release = asyncio.Event()
        surface = FakeSurface()
        turn = FakeTurn()
        session = FakeSession(turn, surface, closing=closing, release=release)
        channel = Channel(
            surface=surface,
            opener=FakeOpener(session),
            timeout=30.0,
            cleanup=CleanupScope.request,
        )

        task = asyncio.ensure_future(channel.send("hello"))
        await asyncio.wait_for(closing.wait(), 5.0)
        task.cancel()
        answer: str | None = None
        try:
            answer = await task
        except asyncio.CancelledError:
            answer = "cancelled"
        finally:
            release.set()
        return answer, len(session.closed), surface.exited

    answer, closes, exited = asyncio.run(scenario())

    assert answer == "the reply"
    assert closes == 1
    assert exited == 1


def test_a_cancelled_cleanup_does_not_close_the_tab_twice() -> None:
    """The cleanup that was cut off is not run again.

    The session is forgotten before the close starts, so a second cleanup
    has nothing left to close — no matter how the first one ended.
    """

    async def scenario() -> int:
        closing = asyncio.Event()
        release = asyncio.Event()
        surface = FakeSurface()
        turn = FakeTurn()
        session = FakeSession(turn, surface, closing=closing, release=release)
        channel = Channel(
            surface=surface,
            opener=FakeOpener(session),
            timeout=30.0,
            cleanup=CleanupScope.shutdown,
        )

        # The server served its request first: now it stops, and the tab
        # goes with it.
        await channel.send("hello")
        task = asyncio.ensure_future(channel.close())
        await asyncio.wait_for(closing.wait(), 5.0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        finally:
            release.set()
        await channel.close()
        return len(session.closed)

    assert asyncio.run(scenario()) == 1


def test_a_cancelled_workflow_cleans_up_once() -> None:
    """A workflow that is cancelled half-way is cleaned up once.

    The tab is not closed between the turns, the cleanup runs when the hold
    ends, it runs inside the lock, and the cancellation of the workflow is
    the error the caller hears.
    """

    async def scenario() -> tuple[bool, list[bool], int, list[str], int]:
        started = asyncio.Event()
        release = asyncio.Event()
        surface = FakeSurface()
        turn = FakeTurn(started=started, release=release, block_on=2)
        session = FakeSession(turn, surface)
        channel = Channel(
            surface=surface,
            opener=FakeOpener(session),
            timeout=30.0,
            cleanup=CleanupScope.request,
        )

        async def workflow() -> None:
            async with channel.hold() as held:
                await held.turn.run("first", budget=10.0)
                await held.turn.run("second", budget=10.0)

        task = asyncio.ensure_future(workflow())
        await asyncio.wait_for(started.wait(), 5.0)
        # The second turn is running: nothing was closed between the turns.
        closed_between = list(session.closed)
        task.cancel()
        cancelled = False
        try:
            await task
        except asyncio.CancelledError:
            cancelled = True
        finally:
            release.set()
        return cancelled, closed_between, len(session.closed), turn.messages, surface.exited

    cancelled, closed_between, closes, messages, exited = asyncio.run(scenario())

    assert cancelled is True
    assert closed_between == []
    assert closes == 1
    assert messages == ["first", "second"]
    assert exited == 1


def test_the_cleanup_leaves_no_close_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cleanup is bounded, and the bound is a real one.

    A close that hangs is cut off when the cleanup's own deadline is spent:
    the answer of the work stands, the lock is released, and nothing of the
    close is left running.
    """
    monkeypatch.setattr(channel_module, "CLEANUP_DEADLINE", 0.25)

    async def scenario() -> tuple[str, bool, list[bool], int]:
        release = asyncio.Event()
        surface = FakeSurface()
        turn = FakeTurn()
        session = FakeSession(turn, surface, release=release)
        channel = Channel(
            surface=surface,
            opener=FakeOpener(session),
            timeout=30.0,
            cleanup=CleanupScope.request,
        )
        answer = await channel.send("hello")
        return answer, session.close_cancelled, session.closed, surface.exited

    started = time.monotonic()
    # The scenario is bounded as well: a cleanup that waits for a close
    # that never ends fails the test instead of hanging it.
    answer, cancelled, held, exited = asyncio.run(asyncio.wait_for(scenario(), 10.0))
    elapsed = time.monotonic() - started

    assert answer == "the reply"
    assert cancelled is True
    assert held == [True]
    assert exited == 1
    assert elapsed < 5.0


# ---------------------------------------------------------------------------
# The open that failed halfway
#
# An open that created a tab and then failed leaves that tab behind, and the
# caller never got a session: nobody else is going to close it. The open
# closes it itself — with the same close contract every other close uses —
# and only when the policy allows it.
# ---------------------------------------------------------------------------


class _HalfOpenChrome:
    """A `chrome-use` that opens a tab, and then the page never comes up."""

    def __init__(
        self,
        binary: Any,
        session: str,
        *,
        cancelled: Any = None,
        exclusive: bool = False,
    ) -> None:
        self.binary = binary
        self.session = session
        self.exclusive = exclusive
        #: Every open, and every close by kind.
        self.opens = 0
        self.closes: list[str] = []
        #: What the open fails with, when it fails.
        self.open_error: BaseException | None = None
        #: Whether the close itself fails.
        self.close_fails = False

    async def open(self, url: str, *, timeout: float, profile: str | None = None) -> None:
        self.opens += 1
        if self.open_error is not None:
            raise self.open_error

    async def eval(self, js: str, *, timeout: float) -> Any:
        if "__cguComposer" in js:
            return {"composer": False, "limited": False}
        return {"ok": False}

    async def close_tabs(
        self, *, timeout: float = 15.0, ignore_cancel: bool = False
    ) -> CloseOutcome:
        self.closes.append("tabs")
        if self.close_fails:
            raise RuntimeError("the tab is stuck")
        return CloseOutcome.closed

    async def close_owned(self, *, timeout: float = 15.0) -> CloseOutcome:
        self.closes.append("owned")
        return CloseOutcome.closed


def _half_open(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cleanup: CleanupScope = CleanupScope.request,
    open_error: BaseException | None = None,
    close_fails: bool = False,
) -> tuple[Channel, _HalfOpenChrome, list[str]]:
    """A channel whose open creates a tab and then fails."""
    chrome = _HalfOpenChrome("/nonexistent/chrome-use", "chatgpt-use-private", exclusive=True)
    chrome.open_error = open_error
    chrome.close_fails = close_fails
    notes: list[str] = []

    def factory(
        binary: Any,
        session: str,
        *,
        cancelled: Any = None,
        exclusive: bool = False,
    ) -> _HalfOpenChrome:
        return chrome

    monkeypatch.setattr(conversation_module, "ChromeUse", factory)
    # The retry pause is a wait, not a behaviour: the tests do not pay it.
    monkeypatch.setattr(conversation_module, "RETRY_PAUSE", 0.0)

    async def never_ready(self: Any, deadline: Any, tries: int) -> bool:
        return False

    monkeypatch.setattr(conversation_module.Conversation, "wait_composer", never_ready)

    opener = BrowserOpener(
        binary="/nonexistent/chrome-use",
        session="chatgpt-use-private",
        profile="relay",
        timeout=5.0,
        exclusive=True,
        cleanup=cleanup,
        diagnostic=notes.append,
    )
    channel = Channel(
        surface=FakeSurface(),
        opener=opener,
        timeout=5.0,
        cleanup=cleanup,
    )
    return channel, chrome, notes


def test_an_open_that_created_a_tab_closes_it_when_it_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tab was created, the composer never appeared, and the open failed.

    The caller never got a session, so nobody else is going to close that
    tab: the open closes it itself, and the failure the caller hears is the
    one the open failed with.
    """
    channel, chrome, notes = _half_open(monkeypatch)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.session_unavailable
    assert chrome.opens >= 1
    assert chrome.closes.count("tabs") == 1, chrome.closes
    assert any("the tab of the failed open is closed" in note for note in notes), notes


def test_a_failed_open_closes_its_tab_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cleanup of a failed open is not run twice."""
    channel, chrome, _ = _half_open(monkeypatch)

    with pytest.raises(AppError):
        asyncio.run(channel.send("hello"))

    assert chrome.closes.count("tabs") == 1, chrome.closes


def test_a_failed_open_that_raises_closes_its_tab_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The page check blew up instead of answering.

    The tab was already created, so it is closed — and the error that blew
    up is the error the caller hears.
    """
    channel, chrome, _ = _half_open(monkeypatch, open_error=RuntimeError("the browser fell over"))

    with pytest.raises(RuntimeError) as caught:
        asyncio.run(channel.send("hello"))

    assert "the browser fell over" in str(caught.value)
    assert chrome.closes.count("tabs") == 1, chrome.closes


def test_a_cancelled_open_is_still_a_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cancelled open is a cancellation, and it holds nothing up.

    The caller asked to stop, so the cleanup does not run behind the stop:
    the cancellation travels on, and it is still a cancellation.
    """
    channel, chrome, _ = _half_open(
        monkeypatch, open_error=AppError(ErrorKind.cancelled, "the open was cancelled")
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.cancelled
    assert chrome.closes.count("tabs") == 0, chrome.closes


def test_a_cleanup_that_fails_does_not_replace_the_failed_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tab is stuck AND the open failed.

    The failure of the open is the one the caller hears, and the cleanup
    says where diagnostics belong: stderr.
    """
    channel, chrome, notes = _half_open(monkeypatch, close_fails=True)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.session_unavailable
    assert chrome.closes.count("tabs") == 1, chrome.closes
    assert any("was not closed" in note for note in notes), notes


def test_an_open_that_failed_keeps_its_tab_when_the_policy_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the policy, the tab of a failed open stays open."""
    channel, chrome, notes = _half_open(monkeypatch, cleanup=CleanupScope.off)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.session_unavailable
    assert chrome.closes.count("tabs") == 0, chrome.closes
    assert notes == []


def test_a_shared_session_is_not_swept_when_its_open_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session another consumer may be using is never swept.

    The policy may say the tab may be closed, but the session is not the
    run's own: its tabs may be theirs.
    """
    chrome = _HalfOpenChrome("/nonexistent/chrome-use", "chatgpt-web")

    def factory(
        binary: Any,
        session: str,
        *,
        cancelled: Any = None,
        exclusive: bool = False,
    ) -> _HalfOpenChrome:
        return chrome

    monkeypatch.setattr(conversation_module, "ChromeUse", factory)
    monkeypatch.setattr(conversation_module, "RETRY_PAUSE", 0.0)

    async def never_ready(self: Any, deadline: Any, tries: int) -> bool:
        return False

    monkeypatch.setattr(conversation_module.Conversation, "wait_composer", never_ready)

    opener = BrowserOpener(
        binary="/nonexistent/chrome-use",
        session="chatgpt-web",
        profile="relay",
        timeout=5.0,
        cleanup=CleanupScope.request,
    )
    channel = Channel(
        surface=FakeSurface(),
        opener=opener,
        timeout=5.0,
        cleanup=CleanupScope.request,
    )

    with pytest.raises(AppError):
        asyncio.run(channel.send("hello"))

    assert chrome.closes.count("tabs") == 0, chrome.closes
