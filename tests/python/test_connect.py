"""The session connect path: which Chrome it drives, and what it reuses.

An explicit `--profile` is an instruction about WHICH Chrome to drive, so
the tab the session happens to have open must not be reused for it — that
tab may well belong to another profile. The relay mode, on the other hand,
is exactly about reusing whatever tab is there.

`--profile auto` is the relay first and then the Chrome profiles that hold a
live chatgpt.com session, so the connect path must actually find those
profiles — and a browser that timed out or was cancelled is not a reason to
try the next candidate.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import Any

import pytest

from chatgpt_use.adapters.browser import conversation as conversation_module
from chatgpt_use.adapters.browser import project_ui as project_ui_module
from chatgpt_use.adapters.browser import scripts as scripts_module
from chatgpt_use.adapters.browser.conversation import WEB_NEW_CHAT_URL, connect
from chatgpt_use.domain.errors import AppError, ErrorKind, Submitted
from chatgpt_use.domain.turn import CloseOutcome


@dataclass
class World:
    """What the fake browser does."""

    #: The profiles whose page refuses to open, and the error it refuses with.
    open_errors: dict[str | None, AppError] = field(default_factory=dict)
    #: The profiles that hold a live chatgpt.com session.
    signed_in: list[str] = field(default_factory=list)
    #: Whether the app's own "New chat" control is there to be clicked.
    new_chat_ok: bool = False
    #: How long the in-place switch takes to answer.
    new_chat_delay: float = 0.0
    #: How long a navigation takes to answer.
    open_delay: float = 0.0
    #: The id the page's own project list holds.
    project_id: str = "gizmo-1"
    #: Whether the page's own project list holds the project at all.
    project_found: bool = True
    #: Where the page says the conversation lives: "member", "not_member"
    #: or "unknown" -- three answers, not two.
    membership: str = "member"


class FakeChrome:
    """A `chrome-use` that records what it was asked to do."""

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
        #: Whether the connect path said the session is this run's own.
        self.exclusive = exclusive
        self.calls: list[tuple[Any, ...]] = []
        #: The timeout every script was given, in order.
        self.timeouts: list[tuple[str, float]] = []
        #: The timeout every close was given, in order.
        self.close_timeouts: list[float] = []
        #: The world this browser plays in.
        self.world = World()
        #: The profile of the last open.
        self.profile: str | None = None

    async def eval(self, js: str, *, timeout: float) -> Any:
        self.calls.append(("eval", js))
        self.timeouts.append((js, timeout))
        if "__cguComposer" in js:
            return {"composer": True, "limited": False}
        if "new chat" in js:
            if self.world.new_chat_delay:
                await asyncio.sleep(self.world.new_chat_delay)
            return {"ok": self.world.new_chat_ok}
        return {"ok": False}

    async def open(self, url: str, *, timeout: float, profile: str | None = None) -> None:
        self.calls.append(("open", url, profile))
        self.profile = profile
        if self.world.open_delay:
            await asyncio.sleep(self.world.open_delay)
        error = self.world.open_errors.get(profile)
        if error is not None:
            raise error

    async def close_tabs(
        self, *, timeout: float = 15.0, ignore_cancel: bool = False
    ) -> CloseOutcome:
        """The cleanup: the tabs this session created, closed by handle."""
        self.calls.append(("close",))
        self.close_timeouts.append(timeout)
        return CloseOutcome.closed

    async def close_owned(self, *, timeout: float = 15.0) -> CloseOutcome:
        """The recovery: the ONE tab this run owns, closed by handle."""
        self.calls.append(("close_owned",))
        self.close_timeouts.append(timeout)
        return CloseOutcome.closed

    async def click(self, selector: str, *, timeout: float) -> None:
        self.calls.append(("click", selector))

    async def press(self, key: str, *, timeout: float, selector: str | None = None) -> None:
        self.calls.append(("press", key, selector))

    async def upload(self, paths: Any, *, timeout: float) -> None:
        self.calls.append(("upload", tuple(paths)))


@dataclass
class Rig:
    """The fake browser world, and every browser the connect path built."""

    world: World = field(default_factory=World)
    chromes: list[FakeChrome] = field(default_factory=list)

    def opens(self) -> list[tuple[Any, ...]]:
        """Every open the browser was asked for."""
        return [call for call in self.chromes[0].calls if call[0] == "open"]

    def profiles(self) -> list[str | None]:
        """The profile of every open, in order."""
        return [call[2] for call in self.chromes[0].calls if call[0] == "open"]

    def evals(self) -> list[str]:
        """Every script the browser was asked to run."""
        return [call[1] for call in self.chromes[0].calls if call[0] == "eval"]

    def timeout_of(self, needle: str) -> float:
        """The timeout the last script mentioning `needle` was given."""
        return next(timeout for js, timeout in reversed(self.chromes[0].timeouts) if needle in js)

    def close_timeouts(self) -> list[float]:
        """The timeout every close was given, in order."""
        return list(self.chromes[0].close_timeouts)


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    """The connect path, wired to a fake browser."""
    made = Rig()

    def factory(
        binary: Any, session: str, *, cancelled: Any = None, exclusive: bool = False
    ) -> FakeChrome:
        chrome = FakeChrome(binary, session, cancelled=cancelled, exclusive=exclusive)
        chrome.world = made.world
        made.chromes.append(chrome)
        return chrome

    monkeypatch.setattr(conversation_module, "ChromeUse", factory)
    # The retry pause is a wait, not a behaviour: the tests do not pay it.
    monkeypatch.setattr(conversation_module, "RETRY_PAUSE", 0.0)
    monkeypatch.setattr(
        conversation_module, "detect_logged_in_profiles", lambda: list(made.world.signed_in)
    )
    return made


def _connect(profile: str, timeout: float = 30.0) -> None:
    asyncio.run(
        connect(
            binary="/nonexistent/chrome-use",
            session="session-issue-15",
            profile=profile,
            timeout=timeout,
        )
    )


def test_an_explicit_profile_is_never_served_by_the_reused_tab(rig: Rig) -> None:
    """The reuse fast path is skipped, and the open carries the profile."""
    _connect("work")

    assert not any("new chat" in js for js in rig.evals()), "the reused tab was consulted"
    assert rig.opens() == [("open", WEB_NEW_CHAT_URL, "work")]


def test_the_relay_mode_still_reuses_the_open_tab(rig: Rig) -> None:
    """Without an explicit profile the fast path is the whole point."""
    _connect("relay")

    assert any("new chat" in js for js in rig.evals()), "the open tab was not reused"
    assert rig.opens() == [("open", WEB_NEW_CHAT_URL, None)]


def test_a_spent_budget_buys_no_in_place_switch(rig: Rig) -> None:
    """The reuse is an optimization, not a second budget: a deadline that is
    already gone stops it before the browser is touched."""
    with pytest.raises(AppError) as caught:
        _connect("relay", timeout=0.0)

    assert caught.value.kind is ErrorKind.timeout
    assert not any("new chat" in js for js in rig.evals()), "the browser was asked anyway"


def test_the_reuse_spends_the_callers_budget(rig: Rig) -> None:
    """The in-place switch gets the caller's budget, and the composer wait
    gets only what is left of it — not a budget of its own."""
    rig.world.new_chat_ok = True
    rig.world.new_chat_delay = 1.0

    _connect("relay", timeout=10.0)

    switch = rig.timeout_of("new chat")
    composer = rig.timeout_of("__cguComposer")
    assert switch <= 10.0, "the switch was given more than the caller asked for"
    assert composer < switch, "the composer wait was given a fresh budget"
    assert composer > 8.0, "the composer wait did not get the remainder"


def test_the_reuse_cannot_outlive_the_deadline(rig: Rig) -> None:
    """A reuse that takes longer than the budget does not hand back a
    connected browser: the run ends with the timeout."""
    rig.world.new_chat_ok = True
    rig.world.new_chat_delay = 1.5

    with pytest.raises(AppError) as caught:
        _connect("relay", timeout=1.0)

    assert caught.value.kind is ErrorKind.timeout


def test_auto_tries_the_relay_first(rig: Rig) -> None:
    """`--profile auto` starts at the relay: it is the browser that is already
    open, and it may well be signed in."""
    rig.world.signed_in = ["Profile 1"]

    _connect("auto")

    assert rig.profiles() == [None]


def test_auto_falls_back_to_a_signed_in_profile(rig: Rig) -> None:
    """The relay's page could not be opened: the profiles that hold a live
    chatgpt.com session are tried next, by name."""
    rig.world.signed_in = ["Profile 1"]
    rig.world.open_errors[None] = AppError(ErrorKind.error, "the page did not load")

    _connect("auto")

    profiles = rig.profiles()
    assert profiles[0] is None
    assert "Profile 1" in profiles


def test_auto_never_guesses_a_profile_that_was_not_detected(rig: Rig) -> None:
    """Only the detected profiles are candidates: the connect path does not
    invent profile names."""
    rig.world.signed_in = []
    rig.world.open_errors[None] = AppError(ErrorKind.error, "the page did not load")

    with pytest.raises(AppError) as caught:
        _connect("auto")

    assert caught.value.kind is ErrorKind.session_unavailable
    assert set(rig.profiles()) == {None}


def test_a_navigation_timeout_is_not_swallowed(rig: Rig) -> None:
    """A browser that timed out is not a profile that is unusable: the run
    stops with the timeout, instead of reporting "no logged-in browser"."""
    rig.world.signed_in = ["Profile 1"]
    rig.world.open_errors[None] = AppError(ErrorKind.timeout, "chrome-use open timed out")

    with pytest.raises(AppError) as caught:
        _connect("auto")

    assert caught.value.kind is ErrorKind.timeout
    assert len(rig.opens()) == 1, "the connect path moved on to another candidate"


def test_a_cancellation_is_not_swallowed(rig: Rig) -> None:
    """A cancelled run is a cancelled run."""
    rig.world.signed_in = ["Profile 1"]
    rig.world.open_errors[None] = AppError(ErrorKind.cancelled, "chrome-use open was cancelled")

    with pytest.raises(AppError) as caught:
        _connect("auto")

    assert caught.value.kind is ErrorKind.cancelled
    assert len(rig.opens()) == 1, "the connect path moved on to another candidate"


def test_no_usable_browser_is_a_session_error(rig: Rig) -> None:
    """Every candidate failed on its own merits: that is a session that is
    not available, not a timeout."""
    rig.world.open_errors[None] = AppError(ErrorKind.error, "the page did not load")

    with pytest.raises(AppError) as caught:
        _connect("auto")

    assert caught.value.kind is ErrorKind.session_unavailable


def test_a_spent_budget_buys_no_login_probe(rig: Rig) -> None:
    """A budget that is gone when the composer never appears ends the call: the
    probe for the signed-out page does not start on a fresh timeout, and the
    candidate is not retried."""
    rig.world.open_delay = 0.6

    with pytest.raises(AppError) as caught:
        _connect("relay", timeout=0.5)

    assert caught.value.kind is ErrorKind.timeout
    assert not any("login-button" in js for js in rig.evals()), "the probe ran anyway"
    assert len(rig.opens()) == 1, "the connect path retried anyway"


def test_the_login_probe_spends_the_callers_budget(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The probe gets what is left of the caller's deadline — not a fresh ten
    seconds of its own."""

    async def never_ready(self: Any, deadline: Any, tries: int) -> bool:
        return False

    monkeypatch.setattr(conversation_module.Conversation, "wait_composer", never_ready)

    with pytest.raises(AppError) as caught:
        _connect("relay", timeout=5.0)

    assert caught.value.kind is ErrorKind.session_unavailable
    probe = rig.timeout_of("login-button")
    assert 0.0 < probe < 10.0, "the probe was given a budget of its own"


def test_the_retry_pause_does_not_outlive_the_budget(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pause before the second try is what is left of the deadline, so a
    connect cannot spend its whole retry pause on top of the caller's budget."""

    async def never_ready(self: Any, deadline: Any, tries: int) -> bool:
        return False

    monkeypatch.setattr(conversation_module.Conversation, "wait_composer", never_ready)
    monkeypatch.setattr(conversation_module, "RETRY_PAUSE", 3.0)

    started = time.monotonic()
    with pytest.raises(AppError):
        _connect("relay", timeout=1.0)
    elapsed = time.monotonic() - started

    assert elapsed < 2.5, f"the connect spent {elapsed:.1f}s on a 1s budget"


def test_the_retry_cleanup_spends_the_callers_budget(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The close before the second try is bounded by the deadline too: the
    cleanup cannot take a budget of its own."""

    async def never_ready(self: Any, deadline: Any, tries: int) -> bool:
        return False

    monkeypatch.setattr(conversation_module.Conversation, "wait_composer", never_ready)

    with pytest.raises(AppError):
        _connect("relay", timeout=5.0)

    assert rig.close_timeouts(), "the tab was never closed"
    assert all(given <= 5.0 for given in rig.close_timeouts()), (
        f"the close was given a budget of its own: {rig.close_timeouts()}"
    )


def test_named_conversation_opens_pinned_url(rig: Rig) -> None:
    seen: list[str] = []
    asyncio.run(
        connect(
            binary="/nonexistent/chrome-use",
            session="s",
            profile="relay",
            timeout=30.0,
            conversation_id="123e4567-e89b-12d3-a456-426614174000",
            on_latch=seen.append,
        )
    )
    assert rig.opens() == [
        ("open", "https://chatgpt.com/c/123e4567-e89b-12d3-a456-426614174000", None)
    ]
    assert seen == ["123e4567-e89b-12d3-a456-426614174000"]


def test_named_conversation_rejects_unsafe_id(rig: Rig) -> None:
    # `validate_conversation_id` raises the store's own error for an unsafe id.
    from chatgpt_use.infrastructure.conversations import ConversationStoreError

    with pytest.raises(ConversationStoreError):
        asyncio.run(
            connect(
                binary="/nonexistent/chrome-use",
                session="s",
                profile="relay",
                timeout=30.0,
                conversation_id="bad/id",
            )
        )


# -- the reused conversation and the project ------------------------------
#
# A named conversation that is reused keeps the place it has. The project it
# was asked for has to be that place: a conversation that has been moved
# elsewhere would answer a different question than the one that was asked.
# The run stops before the prompt -- and it does not move the conversation
# back, because that is a change nobody asked for.

#: The conversation the reuse tests talk about.
NAMED_CONVO = "123e4567-e89b-12d3-a456-426614174000"


class ProjectAwareChrome(FakeChrome):
    """A browser whose page answers the project questions.

    The step is read out of the script itself, so every answer belongs to
    the step it answers.
    """

    def __init__(
        self,
        binary: Any,
        session: str,
        *,
        cancelled: Any = None,
        exclusive: bool = False,
    ) -> None:
        super().__init__(binary, session, cancelled=cancelled, exclusive=exclusive)
        #: The in-place switches the page was asked for.
        self.opened: list[str] = []

    async def eval(self, js: str, *, timeout: float) -> Any:
        self.calls.append(("eval", js))
        self.timeouts.append((js, timeout))
        if "__cguComposer" in js:
            return {"composer": True, "limited": False}
        found = re.search(r'step: "([a-z_]+)"', js)
        step = found.group(1) if found else ""
        if step == "lookup":
            if not self.world.project_found:
                return {"ok": False, "error": "no project", "count": 0, "ready": True}
            return {"ok": True, "id": self.world.project_id, "count": 1, "ready": True}
        if step == "member":
            return {
                "ok": True,
                "member": self.world.membership == "member",
                "state": self.world.membership,
            }
        if NAMED_CONVO in js and "location" in js:
            self.opened.append("in-place")
            return {"ok": True}
        return {"ok": False}


@pytest.fixture
def project_rig(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Rig:
    """The connect path, wired to a browser whose page answers the project steps."""

    def factory(
        binary: Any, session: str, *, cancelled: Any = None, exclusive: bool = False
    ) -> ProjectAwareChrome:
        chrome = ProjectAwareChrome(binary, session, cancelled=cancelled, exclusive=exclusive)
        chrome.world = rig.world
        rig.chromes.append(chrome)
        return chrome

    monkeypatch.setattr(conversation_module, "ChromeUse", factory)
    # The membership is a read: the tests do not wait for it.
    monkeypatch.setattr(project_ui_module, "MEMBER_WINDOW", 0.05)
    monkeypatch.setattr(scripts_module, "STEP_WAIT", 0.0)
    return rig


def _reuse(rig: Rig, project: str, seen: list[str]) -> None:
    """Connect to a named conversation, under a project."""
    asyncio.run(
        connect(
            binary="/nonexistent/chrome-use",
            session="s",
            profile="relay",
            timeout=30.0,
            project=project,
            conversation_id=NAMED_CONVO,
            on_latch=seen.append,
        )
    )


def test_a_reused_conversation_in_the_project_is_used(project_rig: Rig) -> None:
    """The conversation is in the project that was asked for: it is reused."""
    seen: list[str] = []

    _reuse(project_rig, "MyProject", seen)

    assert seen == [NAMED_CONVO]
    chrome = project_rig.chromes[0]
    assert isinstance(chrome, ProjectAwareChrome)
    assert chrome.opened == ["in-place"], "the open tab was not reused"
    assert not any(c[0] == "open" for c in chrome.calls)


def test_a_reused_conversation_moved_to_another_project_is_refused(project_rig: Rig) -> None:
    """It is not in the project any more: the run stops before the prompt."""
    project_rig.world.membership = "not_member"
    seen: list[str] = []

    with pytest.raises(AppError) as raised:
        _reuse(project_rig, "MyProject", seen)

    assert raised.value.submitted is Submitted.no
    assert seen == [], "the conversation was latched anyway"


def test_a_reused_conversation_the_page_cannot_place_is_refused(project_rig: Rig) -> None:
    """A page that cannot say where the conversation lives is refused too.

    It is refused, but it is not refused as if the page had said the
    conversation is elsewhere: the message says what is actually known.
    """
    project_rig.world.membership = "unknown"
    seen: list[str] = []

    with pytest.raises(AppError) as raised:
        _reuse(project_rig, "MyProject", seen)

    assert raised.value.submitted is Submitted.no
    assert seen == [], "the conversation was latched anyway"
    assert "could not tell" in raised.value.message, raised.value.message
    assert not any(call[0] == "click" for call in project_rig.chromes[0].calls), (
        "something was pressed"
    )


def test_a_reused_conversation_no_longer_in_the_project_is_refused(project_rig: Rig) -> None:
    """The project itself is not on the page: the conversation cannot be in it."""
    project_rig.world.project_found = False
    seen: list[str] = []

    with pytest.raises(AppError) as raised:
        _reuse(project_rig, "MyProject", seen)

    assert raised.value.submitted is Submitted.no
    assert seen == []


def test_a_run_without_a_project_checks_nothing(project_rig: Rig) -> None:
    """No project was asked for, so there is no project to check."""
    seen: list[str] = []

    _reuse(project_rig, "", seen)

    assert seen == [NAMED_CONVO]
    assert not any('step: "lookup"' in js for js in project_rig.evals()), "a project was looked up"


def test_a_refused_reuse_sends_no_prompt(project_rig: Rig) -> None:
    """The run stops before the prompt -- and a rerun stops the same way."""
    project_rig.world.membership = "not_member"
    seen: list[str] = []

    for _ in range(2):
        with pytest.raises(AppError) as raised:
            _reuse(project_rig, "MyProject", seen)
        assert raised.value.submitted is Submitted.no

    assert seen == [], "the conversation was latched anyway"
    assert not any(call[0] == "click" for call in project_rig.chromes[0].calls), (
        "something was pressed"
    )


def test_named_conversation_uses_explicit_profile(rig: Rig) -> None:
    seen: list[str] = []
    asyncio.run(
        connect(
            binary="/nonexistent/chrome-use",
            session="s",
            profile="work",
            timeout=30.0,
            conversation_id="123e4567-e89b-12d3-a456-426614174000",
            on_latch=seen.append,
        )
    )
    assert rig.opens() == [
        ("open", "https://chatgpt.com/c/123e4567-e89b-12d3-a456-426614174000", "work")
    ]
    assert seen == ["123e4567-e89b-12d3-a456-426614174000"]


def test_named_conversation_open_failure_does_not_latch(rig: Rig) -> None:
    rig.world.open_errors[None] = AppError(ErrorKind.error, "the page did not load")
    seen: list[str] = []
    with pytest.raises(AppError):
        asyncio.run(
            connect(
                binary="/nonexistent/chrome-use",
                session="s",
                profile="relay",
                timeout=30.0,
                conversation_id="123e4567-e89b-12d3-a456-426614174000",
                on_latch=seen.append,
            )
        )
    assert seen == []


def test_named_conversation_composer_never_ready_does_not_latch(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never_ready(self: Any, deadline: Any, tries: int) -> bool:
        return False

    monkeypatch.setattr(conversation_module.Conversation, "wait_composer", never_ready)
    seen: list[str] = []
    with pytest.raises(AppError):
        asyncio.run(
            connect(
                binary="/nonexistent/chrome-use",
                session="s",
                profile="relay",
                timeout=5.0,
                conversation_id="123e4567-e89b-12d3-a456-426614174000",
                on_latch=seen.append,
            )
        )
    assert seen == []
