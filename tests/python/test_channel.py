"""The channel: the lock, the classification, and the refresh side flow.

Everything here is fake except the lock. The lock is a property of the
operating system, so the busy test uses a second *process* to hold it — the
same way `test_surface_lock.py` does. No test in this file reaches Chrome,
chatgpt.com or a `chrome-use` session.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.application.channel import Channel
from chatgpt_use.application.requests import RefreshRequest
from chatgpt_use.application.use_cases import execute
from chatgpt_use.domain.enums import CleanupScope
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.turn import CloseOutcome, RefreshOutcome
from chatgpt_use.infrastructure.surface_lock import SurfaceLock

#: A fake holder of the surface lock: it takes the lock, says so, and holds
#: it until it is told to let go.
HOLDER = r'''
"""A fake holder of the surface lock."""
import asyncio
import os
import sys
import time
from pathlib import Path

from chatgpt_use.infrastructure.surface_lock import SurfaceLock


async def main():
    lock_path, held, release = (Path(arg) for arg in sys.argv[1:4])
    lock = SurfaceLock(lock_path)
    await lock.acquire()
    held.write_text(str(os.getpid()))
    while not release.exists():
        time.sleep(0.02)
    lock.release()


asyncio.run(main())
'''


# ---------------------------------------------------------------------------
# The fakes
# ---------------------------------------------------------------------------


class FakeSurface:
    """A lock that only remembers whether it was held."""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0

    async def __aenter__(self) -> FakeSurface:
        self.entered += 1
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.exited += 1


class FakeTurn:
    """A turn that answers from a script."""

    def __init__(
        self,
        reply: str = "the reply",
        *,
        error: BaseException | None = None,
        submitted: bool = False,
    ) -> None:
        self.reply = reply
        self.error = error
        self.submitted = submitted
        self.messages: list[str] = []
        self.images: list[str] = []
        #: The conversation the turn landed in, as the channel reports it.
        self.conversation_id: str | None = None

    async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        self.messages.append(message)
        self.images = list(images)
        if self.error is not None:
            raise self.error
        return self.reply


class FakeSession:
    """A live window: a turn, and the refresh side flow."""

    def __init__(
        self,
        turn: FakeTurn,
        outcome: RefreshOutcome | None = None,
        *,
        close_error: BaseException | None = None,
    ) -> None:
        self.turn = turn
        self.outcome = outcome or RefreshOutcome()
        self.refreshed: list[tuple[str, str]] = []
        #: The conversations `resume` waited on, and `cancel` stopped.
        self.waited: list[str] = []
        self.stopped: list[str] = []
        #: How often the cleanup closed this session's tab.
        self.closed: list[float] = []
        #: What the close raised, when it was told to raise something.
        self.close_error = close_error

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        self.waited.append(conversation_id)
        return self.turn.reply

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        self.stopped.append(conversation_id)

    async def refresh(self, connector: str, url: str, *, timeout: float) -> RefreshOutcome:
        self.refreshed.append((connector, url))
        return self.outcome

    async def set_title(self, title: str, *, timeout: float) -> bool:
        raise AssertionError("not used")

    async def close(self, *, timeout: float) -> CloseOutcome:
        self.closed.append(timeout)
        if self.close_error is not None:
            raise self.close_error
        return CloseOutcome.closed


class BlockingSession(FakeSession):
    """A session whose close waits — and is cancelled with the caller."""

    def __init__(self, turn: FakeTurn, started: asyncio.Event) -> None:
        super().__init__(turn)
        self.started = started

    async def close(self, *, timeout: float) -> CloseOutcome:
        self.closed.append(timeout)
        self.started.set()
        await asyncio.sleep(3600)
        raise AssertionError("the close was not cancelled")


class FakeOpener:
    """What opens the session — and what says whether it was asked to."""

    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.opened = 0

    async def open(self) -> FakeSession:
        self.opened += 1
        return self.session


def _channel(
    turn: FakeTurn,
    *,
    outcome: RefreshOutcome | None = None,
    cleanup: CleanupScope = CleanupScope.off,
    session: FakeSession | None = None,
) -> tuple[Channel, FakeSurface, FakeOpener]:
    surface = FakeSurface()
    opener = FakeOpener(session or FakeSession(turn, outcome))
    channel = Channel(surface=surface, opener=opener, timeout=30.0, cleanup=cleanup)
    return channel, surface, opener


# ---------------------------------------------------------------------------
# The channel
# ---------------------------------------------------------------------------


def test_a_turn_returns_the_reply_and_holds_the_lock_while_it_runs() -> None:
    turn = FakeTurn("the reply")
    channel, surface, opener = _channel(turn)

    reply = asyncio.run(channel.send("hello"))

    assert reply == "the reply"
    assert turn.messages == ["hello"]
    assert surface.entered == 1
    assert surface.exited == 1
    assert opener.opened == 1


def test_a_failure_before_the_submit_says_the_prompt_was_not_sent() -> None:
    turn = FakeTurn(error=AppError(ErrorKind.error, "the composer was gone"), submitted=False)
    channel, _, _ = _channel(turn)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.not_submitted
    assert caught.value.submitted is Submitted.no


def test_a_failure_after_the_submit_says_the_reply_did_not_complete() -> None:
    turn = FakeTurn(error=AppError(ErrorKind.error, "the tab vanished"), submitted=True)
    channel, _, _ = _channel(turn)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.incomplete
    assert caught.value.submitted is Submitted.yes


def test_an_ambiguous_submit_is_never_downgraded() -> None:
    """The prompt may or may not be on the server: that answer stands."""
    turn = FakeTurn(
        error=AppError(
            ErrorKind.submit_unknown,
            "the prompt may or may not have been sent",
            submitted=Submitted.unknown,
        ),
        submitted=True,
    )
    channel, _, _ = _channel(turn)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown


def test_a_timeout_keeps_its_kind() -> None:
    turn = FakeTurn(error=AppError(ErrorKind.timeout, "chrome-use eval timed out after 30s"))
    channel, _, _ = _channel(turn)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.timeout
    assert caught.value.submitted is Submitted.no


def test_a_cancellation_is_not_turned_into_a_failure() -> None:
    """A cancelled run is cancelled: it is not an error the tool reports."""
    turn = FakeTurn(error=asyncio.CancelledError())
    channel, _, _ = _channel(turn)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(channel.send("hello"))


# ---------------------------------------------------------------------------
# The cleanup and the cancellation
# ---------------------------------------------------------------------------


def test_a_cancellation_of_the_work_is_not_lost_by_the_cleanup() -> None:
    """The work was cancelled: the cleanup runs on the way out, and the
    cancellation keeps travelling."""
    turn = FakeTurn(error=asyncio.CancelledError())
    session = FakeSession(turn)
    channel, surface, _ = _channel(turn, cleanup=CleanupScope.request, session=session)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(channel.send("hello"))

    assert len(session.closed) == 1
    assert surface.exited == 1


def test_a_cancellation_during_the_cleanup_does_not_replace_the_answer() -> None:
    """The work is done and the answer is in hand: a cancellation that
    arrives while the tab is being closed does not take the answer away."""

    async def scenario() -> tuple[str, int]:
        started = asyncio.Event()
        surface = FakeSurface()
        session = BlockingSession(FakeTurn("the reply"), started)
        channel = Channel(
            surface=surface,
            opener=FakeOpener(session),
            timeout=30.0,
            cleanup=CleanupScope.request,
        )
        task = asyncio.ensure_future(channel.send("hello"))
        await started.wait()
        task.cancel()
        try:
            return await task, surface.exited
        except asyncio.CancelledError:
            return "cancelled", surface.exited

    answer, exited = asyncio.run(scenario())

    assert answer == "the reply"
    assert exited == 1


def test_a_cancellation_during_the_cleanup_does_not_replace_the_failure() -> None:
    """The work failed and the cleanup was cancelled too: the work's
    failure is the one the caller has to hear."""
    turn = FakeTurn(error=AppError(ErrorKind.error, "the composer was gone"))
    session = FakeSession(turn, close_error=asyncio.CancelledError())
    channel, surface, _ = _channel(turn, cleanup=CleanupScope.request, session=session)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.not_submitted
    assert len(session.closed) == 1
    assert surface.exited == 1


def test_the_cleanup_is_not_run_twice() -> None:
    """One close per session: the second cleanup has nothing left to close."""
    turn = FakeTurn()
    session = FakeSession(turn)
    channel, _, _ = _channel(turn, cleanup=CleanupScope.shutdown, session=session)

    asyncio.run(channel.send("hello"))
    asyncio.run(channel.close())
    asyncio.run(channel.close())

    assert len(session.closed) == 1


def test_the_refresh_flow_leaves_the_tab_open() -> None:
    """Closing the tab costs about 45 backend requests and trips the
    account's throttle."""
    outcome = RefreshOutcome(ok=True, connector="chatgpt-useDEV", refresh="Refresh")
    turn = FakeTurn()
    channel, surface, opener = _channel(turn, outcome=outcome)

    result = asyncio.run(channel.refresh("chatgpt-use", "https://chatgpt.com/#settings/Connectors"))

    assert result is outcome
    assert opener.session.refreshed == [("chatgpt-use", "https://chatgpt.com/#settings/Connectors")]
    assert surface.entered == 1
    assert surface.exited == 1


# ---------------------------------------------------------------------------
# The busy surface, across processes
# ---------------------------------------------------------------------------


@pytest.mark.os
def test_a_busy_surface_is_refused_and_the_browser_is_never_touched(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """The surface is concurrency-1: a second run waits, or is told to go
    away. It never drives the browser at the same time."""
    lock_path = tmp_path / "surface.lock"
    script = tmp_path / "holder.py"
    script.write_text(HOLDER)
    held = tmp_path / "held"
    release = tmp_path / "release"
    holder = child(
        [sys.executable, str(script), str(lock_path), str(held), str(release)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 20
        while not held.exists() and time.monotonic() < deadline:
            if holder.poll() is not None:
                error = holder.stderr.read().decode(errors="replace") if holder.stderr else ""
                raise AssertionError(f"the holder died before it held the lock: {error}")
            time.sleep(0.02)
        assert held.exists(), "the holder never took the lock"

        turn = FakeTurn("the reply")
        opener = FakeOpener(FakeSession(turn))
        channel = Channel(
            surface=SurfaceLock(lock_path, busy_fail=True, wait_limit=1.0),
            opener=opener,
            timeout=30.0,
        )

        with pytest.raises(AppError) as caught:
            asyncio.run(channel.send("hello"))

        assert caught.value.kind is ErrorKind.busy
        # The browser was never opened: the lock comes first.
        assert opener.opened == 0
    finally:
        release.write_text("go")
        holder.wait(timeout=20)


# ---------------------------------------------------------------------------
# The refresh use case
# ---------------------------------------------------------------------------


def test_a_finished_refresh_reports_what_it_did() -> None:
    outcome = RefreshOutcome(ok=True, connector="chatgpt-useDEV", refresh="Refresh")

    class FakeChannel:
        async def refresh(self, connector: str, url: str) -> RefreshOutcome:
            return outcome

    result = asyncio.run(
        execute(
            RefreshRequest(connector="chatgpt-use"),
            channel=lambda _options, **_kw: FakeChannel(),  # ty: ignore[invalid-argument-type]
        )
    )

    assert result.status is RequestStatus.completed
    assert result.text is not None
    assert "refresh: done" in result.text


def test_a_missed_refresh_says_how_to_finish_it_by_hand() -> None:
    outcome = RefreshOutcome(ok=False, step="connector-not-found", controls=("chatgpt-useDEV",))

    class FakeChannel:
        async def refresh(self, connector: str, url: str) -> RefreshOutcome:
            return outcome

    result = asyncio.run(
        execute(
            RefreshRequest(connector="chatgpt-use"),
            channel=lambda _options, **_kw: FakeChannel(),  # ty: ignore[invalid-argument-type]
        )
    )

    assert result.status is RequestStatus.failed
    assert result.error is not None
    assert "connector-not-found" in result.error.message
    assert "Settings → Apps" in result.error.message
    assert "chatgpt-useDEV" in result.error.message


# ---------------------------------------------------------------------------
# PR #48 review, finding 4: one hold per logical request
# ---------------------------------------------------------------------------


class _CountingSurface:
    """A surface that records how many times it was held, and by whom."""

    def __init__(self) -> None:
        self.holds = 0
        self.entered = 0

    async def __aenter__(self) -> _CountingSurface:
        self.holds += 1
        self.entered += 1
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.entered -= 1


class _RefusingOnceThenAccepting:
    """A turn that refuses the first attempt for size, then answers."""

    def __init__(self) -> None:
        self.submitted = False
        self.conversation_id = "c-1"
        self.messages: list[str] = []

    async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        self.messages.append(message)
        if len(self.messages) == 1:
            from chatgpt_use.domain.reduction import PromptRejectedTooLong

            raise PromptRejectedTooLong("too long")
        self.submitted = True
        return "the answer"


def _holding_channel(turn: object) -> tuple[Channel, _CountingSurface]:
    surface = _CountingSurface()
    channel = Channel(
        surface=surface,
        opener=FakeOpener(FakeSession(turn)),  # ty: ignore[invalid-argument-type]
        timeout=30.0,
    )
    return channel, surface


def test_a_reduced_retry_keeps_the_surface_for_the_whole_request() -> None:
    """#48/4: another run must not get the tab between the refusal and the retry.

    The rejected prompt is typed into the tab's conversation; if the lock were
    released between attempts, another run could move that tab first.
    """
    turn = _RefusingOnceThenAccepting()
    channel, surface = _holding_channel(turn)

    async def attempts() -> object:
        yield "the first attempt"
        yield "the smaller attempt"

    reply = asyncio.run(channel.send_attempts(attempts()))  # ty: ignore[invalid-argument-type]

    assert reply == "the answer"
    assert turn.messages == ["the first attempt", "the smaller attempt"]
    assert surface.holds == 1, "the surface is taken once for the logical request"
    assert surface.entered == 0, "and given back once, at the end"


def test_a_normal_send_still_takes_and_releases_the_surface() -> None:
    """The single-attempt path is unchanged: one hold, released."""
    turn = FakeTurn("the reply")
    channel, surface = _holding_channel(turn)

    assert asyncio.run(channel.send("hello")) == "the reply"
    assert surface.holds == 1
    assert surface.entered == 0


def test_the_session_is_opened_once_for_a_reduced_retry() -> None:
    """Reopening per attempt would also cost a page load per attempt."""
    turn = _RefusingOnceThenAccepting()
    surface = _CountingSurface()
    opener = FakeOpener(FakeSession(turn))  # ty: ignore[invalid-argument-type]
    channel = Channel(surface=surface, opener=opener, timeout=30.0)

    async def attempts() -> object:
        yield "first"
        yield "second"

    asyncio.run(channel.send_attempts(attempts()))  # ty: ignore[invalid-argument-type]
    assert opener.opened == 1


class _SlowRefusingTurn:
    """A turn that refuses at size, after burning part of its budget."""

    def __init__(self, delay: float = 0.2) -> None:
        self.submitted = False
        self.conversation_id = "c-1"
        self.delay = delay
        self.budgets: list[float] = []

    async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        from chatgpt_use.domain.reduction import PromptRejectedTooLong

        self.budgets.append(budget)
        await asyncio.sleep(self.delay)
        raise PromptRejectedTooLong("too long")


def test_every_attempt_gets_what_is_left_of_one_budget() -> None:
    """#48/2: five retries must not mean five timeouts.

    The caller sets `--timeout`; that is the budget of the whole request, the
    retries included, so each attempt gets what is left and no attempt starts
    once it is gone.
    """
    from chatgpt_use.domain.turn import Deadline

    turn = _SlowRefusingTurn(delay=0.2)
    channel, _surface = _holding_channel(turn)
    channel.timeout = 999.0  # the whole timeout must NOT be handed out per attempt

    async def attempts() -> object:
        for index in range(10):
            yield f"attempt {index}"

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send_attempts(attempts(), deadline=Deadline.in_seconds(0.9)))  # ty: ignore[invalid-argument-type]

    assert caught.value.kind is ErrorKind.timeout
    assert len(turn.budgets) < 10, "a spent budget stops the retries"
    assert all(later < earlier for earlier, later in pairwise(turn.budgets)), (
        f"each attempt gets the remainder, not a fresh timeout: {turn.budgets}"
    )
    assert max(turn.budgets) <= 0.9


def test_no_attempt_starts_after_the_budget_is_spent() -> None:
    """The last failure turns into the turn's own `timeout`, not a new try."""
    from chatgpt_use.domain.turn import Deadline

    turn = _SlowRefusingTurn(delay=0.15)
    channel, _surface = _holding_channel(turn)

    async def attempts() -> object:
        for index in range(20):
            yield f"attempt {index}"

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send_attempts(attempts(), deadline=Deadline.in_seconds(0.4)))  # ty: ignore[invalid-argument-type]
    assert caught.value.kind is ErrorKind.timeout
    assert "no time left" in caught.value.message


# ---------------------------------------------------------------------------
# PR #48 review, third round
# ---------------------------------------------------------------------------


class _CoolingPacing:
    """A pacing port that starts clear, then reports a cooldown."""

    def __init__(self) -> None:
        self.cooling = False
        self.reads = 0

    def refuse_message(self) -> str | None:
        self.reads += 1
        return "rate-limited: cooling down" if self.cooling else None

    def page_load(self) -> None:
        return None

    def sent(self) -> None:
        return None

    def rate_limited(self) -> None:
        self.cooling = True


class _WaitingSurface:
    """A surface whose wait is when the cooldown appears."""

    def __init__(self, pacing: _CoolingPacing) -> None:
        self.pacing = pacing
        self.entered = 0

    async def __aenter__(self) -> _WaitingSurface:
        # The run we queue behind finishes and records its throttle here.
        self.pacing.cooling = True
        self.entered += 1
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


def test_the_cooldown_is_read_again_after_waiting_for_the_surface() -> None:
    """#48/1: the run we waited for may be the one that tripped the throttle.

    Checking only before the wait lets a queued run open the browser — about 45
    requests — while the account is already cooling down, which is exactly what
    deepens a throttle.
    """
    pacing = _CoolingPacing()
    surface = _WaitingSurface(pacing)
    turn = FakeTurn("the reply")
    opener = FakeOpener(FakeSession(turn))
    channel = Channel(
        surface=surface,
        opener=opener,
        timeout=30.0,
        pacing=pacing,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send("hello"))

    assert caught.value.kind is ErrorKind.rate_limited
    assert opener.opened == 0, "the browser must not be opened during a cooldown"
    assert pacing.reads >= 2, "the cooldown is read before and after the wait"


def test_send_attempts_also_rechecks_the_cooldown_after_the_wait() -> None:
    """Both paths, because both open the browser."""
    pacing = _CoolingPacing()
    surface = _WaitingSurface(pacing)
    turn = FakeTurn("the reply")
    opener = FakeOpener(FakeSession(turn))
    channel = Channel(
        surface=surface,
        opener=opener,
        timeout=30.0,
        pacing=pacing,
    )

    async def attempts() -> object:
        yield "the message"

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.send_attempts(attempts()))  # ty: ignore[invalid-argument-type]
    assert caught.value.kind is ErrorKind.rate_limited
    assert opener.opened == 0


def test_a_clear_cooldown_after_the_wait_still_opens() -> None:
    """The re-check must not block a run that is genuinely allowed."""
    pacing = _CoolingPacing()
    surface = _CountingSurface()
    turn = FakeTurn("the reply")
    opener = FakeOpener(FakeSession(turn))
    channel = Channel(
        surface=surface,
        opener=opener,
        timeout=30.0,
        pacing=pacing,
    )
    assert asyncio.run(channel.send("hello")) == "the reply"
    assert opener.opened == 1


# ---------------------------------------------------------------------------
# PR #48 review, fourth round: one opening policy, no bypasses
# ---------------------------------------------------------------------------


class _RecordingPacing:
    """A pacing port that records page loads and reports a cooldown."""

    def __init__(self, cooling: bool = False) -> None:
        self.cooling = cooling
        self.loads = 0
        self.reads = 0

    def refuse_message(self) -> str | None:
        self.reads += 1
        return "rate-limited: cooling down" if self.cooling else None

    def page_load(self) -> None:
        self.loads += 1

    def sent(self) -> None:
        return None

    def rate_limited(self) -> None:
        self.cooling = True


def _channel_with(
    pacing: _RecordingPacing, *, turn: FakeTurn | None = None
) -> tuple[Channel, FakeOpener]:
    opener = FakeOpener(FakeSession(turn or FakeTurn("the reply")))
    channel = Channel(
        surface=FakeSurface(),
        opener=opener,
        timeout=30.0,
        pacing=pacing,
    )
    return channel, opener


def test_resume_refuses_to_open_the_browser_during_a_cooldown() -> None:
    """#48/1: `resume` used to open the page during a known cooldown."""
    pacing = _RecordingPacing(cooling=True)
    channel, opener = _channel_with(pacing)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.await_reply("c-1", budget=10.0))

    assert caught.value.kind is ErrorKind.rate_limited
    assert opener.opened == 0
    assert pacing.loads == 0, "a refused run is not a page load"


def test_refresh_refuses_to_open_the_browser_during_a_cooldown() -> None:
    """The same policy, because a refresh also loads a page."""
    pacing = _RecordingPacing(cooling=True)
    channel, opener = _channel_with(pacing)

    with pytest.raises(AppError) as caught:
        asyncio.run(channel.refresh("connector", "https://chatgpt.com/#settings/Connectors"))

    assert caught.value.kind is ErrorKind.rate_limited
    assert opener.opened == 0
    assert pacing.loads == 0


def test_cancel_still_runs_during_a_cooldown_and_counts_the_load() -> None:
    """A stop ends traffic instead of adding it.

    Refusing it would leave a generation running with nobody able to stop it,
    which is worse than the page load it costs. The load is still counted.
    """
    pacing = _RecordingPacing(cooling=True)
    channel, opener = _channel_with(pacing)

    asyncio.run(channel.cancel_pinned("c-1", budget=10.0))

    assert opener.opened == 1, "a safety stop is not blocked by the cooldown"
    assert pacing.loads == 1, "but its page load is part of the account's traffic"


@pytest.mark.parametrize("command", ["send", "send_attempts", "await_reply", "refresh", "cancel"])
def test_every_browser_open_is_counted_as_a_page_load(command: str) -> None:
    """Pacing is about the requests the account sees, not about one command."""
    pacing = _RecordingPacing()
    channel, opener = _channel_with(pacing)

    async def run() -> object:
        if command == "send":
            return await channel.send("hello")
        if command == "send_attempts":

            async def attempts() -> object:
                yield "hello"

            return await channel.send_attempts(attempts())  # ty: ignore[invalid-argument-type]
        if command == "await_reply":
            return await channel.await_reply("c-1", budget=10.0)
        if command == "refresh":
            return await channel.refresh("connector", "https://chatgpt.com/#settings/Connectors")
        return await channel.cancel_pinned("c-1", budget=10.0)

    asyncio.run(run())
    assert opener.opened == 1, command
    assert pacing.loads == 1, f"{command} must be counted in the pacing ledger"


def test_the_cooldown_is_only_read_once_per_open_when_there_is_no_contention() -> None:
    """The pre-lock refusal is a cheap check; the open reads it once more."""
    pacing = _RecordingPacing()
    channel, _opener = _channel_with(pacing)
    asyncio.run(channel.send("hello"))
    assert pacing.reads == 2, "one cheap refusal, one read inside the lock"
