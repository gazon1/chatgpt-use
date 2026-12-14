"""The browser-lifecycle guarantees, at the public boundary (issue #43).

Everything here drives the *public* ask path — `use_cases.execute` with an
`AskRequest` — through the real `Channel`, the real `SurfaceLock`, the
real `TurnRunner` and the real `chrome-use` adapter. The binary behind that
adapter is a fake that hangs, answers or fails on demand, so the process
layer is real and Chrome is not: no test here reaches chatgpt.com.

The properties pinned are the ones the private layers already have, seen
from the outside: a lock that cannot be taken never reaches the browser, a
real contention is `busy`, the submission evidence survives the boundary, the
lock is released on every path, and the cleanup touches only the child this
invocation started.

The CLI is the other end of the same boundary, and it is driven here too —
the real `ask` command, over the real runtime seam, with the same fake
browser behind it. What it prints is the envelope and the one diagnostic
line, and the two have to agree about the submission.

One boundary is NOT covered here, and cannot be: a SIGKILL, or a Windows
`TerminateProcess`, runs no in-process cleanup, so the child is left behind
on every platform (`docs/browser-ownership.md` §1.2). This suite proves the
stops the parent can observe; it claims nothing about the others, and nothing
in it kills by process name or by process tree.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from typer.testing import CliRunner

from chatgpt_use import cli
from chatgpt_use.adapters.browser import process as process_adapter
from chatgpt_use.adapters.browser.chrome_use import ChromeUse
from chatgpt_use.adapters.browser.conversation import Conversation
from chatgpt_use.adapters.browser.page import Page
from chatgpt_use.adapters.browser.turn import SUBMIT_WINDOWS, TurnRunner
from chatgpt_use.application.channel import Channel
from chatgpt_use.application.requests import AskRequest, CommandRequest
from chatgpt_use.application.use_cases import execute
from chatgpt_use.composition import Runtime
from chatgpt_use.domain.errors import ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import CommandOutcome
from chatgpt_use.domain.turn import (
    CloseOutcome,
    ComposerState,
    Fingerprint,
    PageReading,
    PageState,
    ReadingKind,
    RefreshOutcome,
    RejectionReading,
    SendOptions,
    UserTurns,
    composer_fingerprint,
)
from chatgpt_use.infrastructure import surface_lock
from chatgpt_use.infrastructure.surface_lock import SurfaceLock

#: Real child processes, real locks: this is an OS integration test.
pytestmark = pytest.mark.os

#: The fake `chrome-use`: it answers, hangs, fails, or logs what it was asked for.
FAKE_CHROME_USE = '''
"""A fake chrome-use binary. It never touches a browser."""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
command = sys.argv[1] if len(sys.argv) > 1 else ""


def _names(name):
    path = os.path.join(HERE, name)
    if not os.path.exists(path):
        return []
    with open(path) as handle:
        return [line.strip() for line in handle if line.strip()]


with open(os.path.join(HERE, "calls.log"), "a") as handle:
    print(command, file=handle)
with open(os.path.join(HERE, "pid-" + command + ".txt"), "w") as handle:
    print(os.getpid(), file=handle)

if command in _names("fail.txt"):
    print("the fake chrome-use was told to fail", file=sys.stderr)
    raise SystemExit(3)
if command in _names("hang.txt"):
    time.sleep(600)
reply = os.path.join(HERE, "reply-" + command + ".txt")
if os.path.exists(reply):
    with open(reply) as handle:
        sys.stdout.write(handle.read())
    raise SystemExit(0)
print("{}")
'''

#: A holder of the surface lock in its own process: a lock is a property of
#: the operating system, not of a Python object.
HOLDER = """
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
"""

#: The ways a run can end. Every one of them has to give the surface back.
TERMINAL_OUTCOMES = ("success", "timeout", "late_spawn", "stalled_spawn", "cancelled", "error")

#: What each of them has to look like, so a scenario that never got that far
#: cannot pass as one that did.
EXPECTED: dict[str, tuple[RequestStatus, ErrorKind | None]] = {
    "success": (RequestStatus.completed, None),
    "timeout": (RequestStatus.failed, ErrorKind.timeout),
    "late_spawn": (RequestStatus.failed, ErrorKind.timeout),
    "stalled_spawn": (RequestStatus.failed, ErrorKind.timeout),
    "cancelled": (RequestStatus.cancelled, ErrorKind.cancelled),
    "error": (RequestStatus.incomplete, ErrorKind.submit_unknown),
}


# ---------------------------------------------------------------------------
# The fake browser
# ---------------------------------------------------------------------------


class FakeChrome:
    """The fake binary: where it is, and what it is told to do."""

    def __init__(self, binary: Path, here: Path) -> None:
        self.binary = binary
        self.here = here

    def hang(self, *commands: str) -> None:
        """The named commands never answer."""
        (self.here / "hang.txt").write_text("\n".join(commands))

    def fail(self, *commands: str) -> None:
        """The named commands exit non-zero."""
        (self.here / "fail.txt").write_text("\n".join(commands))

    def reply(self, command: str, payload: str) -> None:
        """The named command answers with this text."""
        (self.here / f"reply-{command}.txt").write_text(payload)

    def calls(self) -> list[str]:
        """The commands the binary was asked for, in order."""
        log = self.here / "calls.log"
        if not log.exists():
            return []
        return [line.strip() for line in log.read_text().splitlines() if line.strip()]

    def pid_file(self, command: str) -> Path:
        """Where the fake writes the pid of the process it ran as."""
        return self.here / f"pid-{command}.txt"

    def pid(self, command: str) -> int:
        """The pid the fake recorded for that command."""
        return int(self.pid_file(command).read_text().strip())

    def adapter(self, *, cancelled: Callable[[], bool] | None = None) -> ChromeUse:
        """The real adapter, pointed at the fake binary."""
        return ChromeUse(self.binary, "boundary-test", cancelled=cancelled)


class FakePage:
    """A page that answers from a script.

    The calls that decide the submission evidence — the Enter press and the
    read that follows it — go through the real `chrome-use` adapter, so the
    process layer is inside the boundary this file tests.
    """

    def __init__(self, chrome: ChromeUse) -> None:
        self.chrome = chrome
        self.text = ""
        #: What the last press took out of the composer: the message that was
        #: sent, as the page now shows it in the turn it holds.
        self.sent = ""
        self.pressed = False

    async def composer(self, timeout: float) -> ComposerState:
        return ComposerState(composer=True)

    async def state(self, timeout: float) -> PageReading:
        # Before the Enter the page shows no assistant turn; after it, it
        # shows the user turn that was sent and the reply the fake holds.
        state = (
            PageState(user_count=1, assistant_count=1, atext="a reply")
            if self.pressed
            else PageState()
        )
        return PageReading(kind=ReadingKind.ok, state=state)

    async def click(self, selector: str, timeout: float) -> None:
        return None

    async def clear_composer(self, timeout: float) -> bool:
        self.text = ""
        return True

    async def fingerprint(self, timeout: float) -> Fingerprint:
        count, digest = composer_fingerprint(self.text)
        return Fingerprint(n=count, h=digest)

    async def insert_text(self, text: str, timeout: float) -> bool:
        await self.chrome.run(["insert", text], timeout=timeout)
        self.text += text
        return True

    async def dispatch_enter(self, timeout: float) -> bool:
        return True

    async def press(self, key: str, timeout: float) -> None:
        await self.chrome.run(["press", key], timeout=timeout)
        self.pressed = True
        # A page that takes the message out of the composer when it is sent:
        # the composer is empty afterwards, and that emptiness is what says
        # that the press did something.
        self.sent = self.text
        self.text = ""

    async def rejection(self, timeout: float) -> RejectionReading:
        return RejectionReading()

    async def convo_id(self, timeout: float) -> str:
        return ""

    async def last_assistant(self, timeout: float) -> str:
        return "a reply"

    async def user_turns(self, timeout: float) -> UserTurns:
        if not self.pressed:
            # The baseline: nothing has been sent yet.
            return UserTurns(count=0)
        raw = await self.chrome.run(["turns"], timeout=timeout)
        count = int(json.loads(raw).get("count", 0))
        if count == 0:
            # Nothing to say: an empty snapshot says nothing about the turn
            # that may be there, so it says nothing.
            return UserTurns(count=0)
        # The turn that appeared is NAMED and it HOLDS the message that was
        # sent: the submit is a correlation, and a count alone cannot say
        # that the turn is ours.
        return UserTurns(count=count, ids=("turn-1",), known=("turn-1",), texts=(self.sent,))


class FakeSession:
    """A live window: the real turn, and nothing else.

    The side flow of a session — waiting for a reply, stopping one, the
    refresh — is not on this path, so it says so instead of pretending.
    """

    def __init__(self, turn: TurnRunner) -> None:
        self.turn = turn

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        raise NotImplementedError

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError

    async def refresh(self, connector: str, url: str, *, timeout: float) -> RefreshOutcome:
        raise NotImplementedError

    async def set_title(self, title: str, *, timeout: float) -> bool:
        # The title flow is not on this path either: a rename cannot be seen
        # here, and a fake that said it could would be believing its own word.
        return False

    async def close(self, *, timeout: float) -> CloseOutcome:
        """The tab goes away when the work is done (issue #99)."""
        return CloseOutcome.closed


class FakeOpener:
    """What opens the session — and what says whether it was asked to."""

    def __init__(self, session: FakeSession) -> None:
        self.session = session
        self.opened = 0

    async def open(self) -> FakeSession:
        self.opened += 1
        return self.session


# ---------------------------------------------------------------------------
# The wiring
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_chrome(tmp_path: Path) -> FakeChrome:
    """A fake `chrome-use` binary, and the files that steer it."""
    script = tmp_path / "fake_chrome_use.py"
    script.write_text(FAKE_CHROME_USE)
    if os.name == "nt":
        binary = tmp_path / "chrome-use.cmd"
        binary.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        binary = tmp_path / "chrome-use"
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        binary.chmod(0o755)
    return FakeChrome(binary, tmp_path)


def _wiring(
    page: FakePage,
    lock_path: Path,
    *,
    timeout: float = 5.0,
    submit_windows: Sequence[float] = SUBMIT_WINDOWS,
    options: SendOptions | None = None,
) -> tuple[Channel, FakeOpener]:
    """The channel the public path drives: a real lock, a real turn."""
    surface = SurfaceLock(lock_path, wait_limit=1.0)
    # The fake is the part of the page this path asks for; the rest of the
    # protocol is not on it.
    turn = TurnRunner(
        cast(Page, page),
        Conversation(cast(Page, page)),
        options=options,
        submit_windows=submit_windows,
    )
    opener = FakeOpener(FakeSession(turn))
    return Channel(surface=surface, opener=opener, timeout=timeout), opener


def _ask(channel: Channel, **kwargs: Any) -> CommandOutcome:
    """One ask through the public use case."""
    request = AskRequest(prompt="hello", **kwargs)
    return asyncio.run(execute(request, channel=lambda options, **_rest: channel))


def _error(outcome: CommandOutcome) -> Any:
    assert outcome.error is not None, outcome
    return outcome.error


# ---------------------------------------------------------------------------
# The lock, at the boundary
# ---------------------------------------------------------------------------


def test_a_lock_that_cannot_be_opened_never_reaches_the_browser(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """A run that cannot open the lock fails closed, before the browser.

    The lock is the only thing that keeps two runs off the shared ChatGPT
    surface, so a lock file we cannot open is an error and not a warning.
    """
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    page = FakePage(fake_chrome.adapter())
    channel, opener = _wiring(page, blocker / "surface.lock")

    outcome = _ask(channel, json_output=True)

    assert outcome.status is RequestStatus.failed
    assert _error(outcome).kind is ErrorKind.error
    assert "surface lock" in _error(outcome).message
    assert opener.opened == 0
    assert fake_chrome.calls() == []


def test_a_lock_that_cannot_be_taken_never_reaches_the_browser(
    tmp_path: Path, fake_chrome: FakeChrome, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock that fails for any other reason is a failure, not a busy surface.

    Reporting "busy" for a broken lock would send the caller round the loop
    again and again; the browser must not be touched on a lock we do not hold.
    """

    def broken(_fd: int) -> bool:
        raise OSError(errno.EIO, "the filesystem does not lock")

    monkeypatch.setattr(surface_lock, "_try_lock", broken)
    page = FakePage(fake_chrome.adapter())
    channel, opener = _wiring(page, tmp_path / "surface.lock")

    outcome = _ask(channel, json_output=True)

    assert outcome.status is RequestStatus.failed
    assert _error(outcome).kind is ErrorKind.error
    assert "surface lock" in _error(outcome).message
    assert opener.opened == 0
    assert fake_chrome.calls() == []


def test_a_real_contention_is_busy_and_never_reaches_the_browser(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """Somebody else holding the surface is `busy`, and the browser is untouched."""
    lock_path = tmp_path / "surface.lock"
    held = tmp_path / "held"
    release = tmp_path / "release"
    holder = subprocess.Popen(
        (sys.executable, "-c", HOLDER, str(lock_path), str(held), str(release)),
        env=dict(os.environ),
    )
    try:
        _await_file(held, holder)
        page = FakePage(fake_chrome.adapter())
        channel, opener = _wiring(page, lock_path)

        outcome = _ask(channel, json_output=True)

        assert outcome.status is RequestStatus.busy
        assert _error(outcome).kind is ErrorKind.busy
        assert opener.opened == 0
        assert fake_chrome.calls() == []
    finally:
        release.write_text("go")
        holder.wait(timeout=20)


@pytest.mark.parametrize("outcome", TERMINAL_OUTCOMES)
def test_the_surface_is_given_back_on_every_path(
    outcome: str,
    tmp_path: Path,
    fake_chrome: FakeChrome,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every way a run can end gives the surface back, and leaves the file alone.

    The lock is the only thing that keeps two runs off the shared ChatGPT
    surface, so it has to be given back on *every* path — and the file has
    to stay the same one: it is the file other tools in the family lock too,
    and unlinking it would let a third process lock a *new* inode while the
    old holder still holds the old one.
    """
    lock_path = tmp_path / "surface.lock"

    ended = _terminal_run(outcome, lock_path, fake_chrome, monkeypatch)

    # The run really got that far, and the surface is free again.
    status, kind = EXPECTED[outcome]
    assert ended.status is status
    if kind is None:
        assert ended.error is None
    else:
        assert _error(ended).kind is kind
    _assert_the_surface_is_free(lock_path)


def test_the_os_releases_the_lock_when_the_owner_is_killed(tmp_path: Path) -> None:
    """A dead owner leaves the lock free, and the file exactly where it was.

    The kernel gives the lock back when the holder's descriptor closes, so a
    holder that is killed cannot leave the lock stale — and nobody unlinks
    the file to "recover" it.
    """
    lock_path = tmp_path / "surface.lock"
    held = tmp_path / "held"
    release = tmp_path / "release"
    holder = subprocess.Popen(
        (sys.executable, "-c", HOLDER, str(lock_path), str(held), str(release)),
        env=dict(os.environ),
    )
    _await_file(held, holder)
    inode = lock_path.stat().st_ino

    holder.kill()
    holder.wait(timeout=20)

    # The second process takes the same existing file, at once.
    lock = SurfaceLock(lock_path, wait_limit=0.0)
    asyncio.run(lock.acquire())
    lock.release()
    assert lock_path.exists()
    assert lock_path.stat().st_ino == inode


# ---------------------------------------------------------------------------
# The submission evidence, at the boundary
# ---------------------------------------------------------------------------


def test_a_cancellation_before_enter_says_the_prompt_was_not_sent(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """A cancel while the message is being typed is `submitted: no`.

    No submit action was dispatched, so nothing was sent: the caller may
    send it again, and the envelope has to say so. This is the contrast to
    the cancel *during* the Enter, which cannot say it.
    """
    fake_chrome.hang("insert")
    page = FakePage(fake_chrome.adapter(cancelled=lambda: True))
    channel, _opener = _wiring(page, tmp_path / "surface.lock")

    outcome = _ask(channel, json_output=True)

    assert outcome.status is RequestStatus.cancelled
    assert _error(outcome).kind is ErrorKind.cancelled
    assert _error(outcome).submitted is Submitted.no
    # The Enter was never pressed: the turn never got that far.
    assert "press" not in fake_chrome.calls()


def test_a_cancellation_during_the_enter_says_the_submission_is_unknown(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """A cancel while the Enter is being delivered is `submitted: unknown`.

    The `chrome-use` child may have delivered Enter to Chrome before it was
    killed: the action is out of our hands the moment it is dispatched, so
    the prompt may be on the server and nothing may say it is not. A caller
    that reads "not sent" here would send the same paid prompt twice.
    """
    fake_chrome.hang("press")
    page = FakePage(fake_chrome.adapter(cancelled=lambda: "press" in fake_chrome.calls()))
    channel, _opener = _wiring(page, tmp_path / "surface.lock")

    outcome = _ask(channel, json_output=True)

    assert outcome.status is RequestStatus.cancelled
    assert _error(outcome).kind is ErrorKind.cancelled
    assert _error(outcome).submitted is Submitted.unknown
    assert outcome.to_json()["error"]["submitted"] == "unknown"
    # The Enter really was dispatched: the action was in flight when the
    # cancel arrived.
    assert "press" in fake_chrome.calls()
    # And nothing was sent twice: an ambiguous submit is never retried.
    assert fake_chrome.calls().count("press") == 1


def test_a_cancellation_after_enter_says_the_submission_is_unknown(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """A cancel after the Enter is `submitted: unknown`, whatever the adapter said.

    The adapter maps a cancelled `chrome-use` to `submitted: no`, which is
    only true before the submit action. After it, the prompt may be on the
    server, and nothing may downgrade that to "not sent".
    """
    fake_chrome.hang("turns")
    # The cancel waits for the evidence this test asserts: the "turns" call
    # is in the log, so the child is stopped with it written down. Keying the
    # cancel on the page state instead races the child that writes the log —
    # the parent stops the child before it starts, and the test fails on a
    # machine that is busy.
    page = FakePage(fake_chrome.adapter(cancelled=lambda: "turns" in fake_chrome.calls()))
    channel, _opener = _wiring(page, tmp_path / "surface.lock")

    outcome = _ask(channel, json_output=True)

    assert _error(outcome).submitted is Submitted.unknown
    # The Enter really was pressed: the path really reached the browser.
    assert fake_chrome.calls() == ["insert", "press", "turns"]


def test_an_error_after_enter_is_reported_as_a_submission_unknown(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """A failure after the Enter is `submit_unknown`, never "not sent"."""
    fake_chrome.fail("turns")
    page = FakePage(fake_chrome.adapter())
    channel, _opener = _wiring(page, tmp_path / "surface.lock")

    outcome = _ask(channel, json_output=True)

    assert outcome.status is RequestStatus.incomplete
    assert _error(outcome).kind is ErrorKind.submit_unknown
    assert _error(outcome).submitted is Submitted.unknown
    assert fake_chrome.calls() == ["insert", "press", "turns"]


def test_a_submit_that_cannot_be_confirmed_says_unknown_in_words_too(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """The ladder's own failure is unknown — and its words say so.

    No new user turn appeared after Enter, the send button and the fallback
    Enter, so the prompt may or may not be on the server. A diagnostic that
    said "never submitted" would invite the caller to send it again.
    """
    page = FakePage(fake_chrome.adapter())
    channel, _opener = _wiring(page, tmp_path / "surface.lock", submit_windows=(0.1, 0.1, 0.1))

    outcome = _ask(channel)

    assert outcome.status is RequestStatus.incomplete
    assert _error(outcome).kind is ErrorKind.submit_unknown
    assert _error(outcome).submitted is Submitted.unknown
    stderr = outcome.stderr
    assert stderr is not None
    assert "never submitted" not in stderr
    assert "not sent" not in stderr


def test_the_json_envelope_and_the_human_diagnostic_agree(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """The envelope and the stderr line tell the same story.

    One run in `--json` and one without: the same failure, the same kind and
    the same submission state — and the human line never claims that nothing
    was sent while the envelope says the submission is unknown.
    """
    fake_chrome.hang("turns")
    lock_path = tmp_path / "surface.lock"

    def fresh() -> Channel:
        page = FakePage(fake_chrome.adapter(cancelled=lambda: page.pressed))
        channel, _opener = _wiring(page, lock_path)
        return channel

    envelope = _ask(fresh(), json_output=True).to_json()
    diagnostic = _ask(fresh())

    assert envelope["error"]["submitted"] == "unknown"
    stderr = diagnostic.stderr
    assert stderr == f"error: {envelope['error']['message']}"
    assert _error(diagnostic).submitted is Submitted.unknown
    assert stderr is not None
    assert "not sent" not in stderr
    assert "never submitted" not in stderr


def test_the_cli_prints_what_the_boundary_produced(
    tmp_path: Path, fake_chrome: FakeChrome, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The CLI renders the boundary's outcome: the envelope, and the line.

    The boundary is the application and the channel; the CLI is what the
    user actually sees. One run with `--json` and one without: the same
    failure, the same submission state, and the human line never claims
    that nothing was sent while the envelope says the submission is
    unknown.
    """
    fake_chrome.hang("turns")
    lock_path = tmp_path / "surface.lock"

    async def run(request: CommandRequest) -> CommandOutcome:
        page = FakePage(fake_chrome.adapter(cancelled=lambda: page.pressed))
        channel, _opener = _wiring(page, lock_path)
        return await execute(request, channel=lambda options, **_rest: channel)

    monkeypatch.setattr(cli, "build_runtime", lambda: Runtime(execute=run))
    runner = CliRunner()

    envelope_run = runner.invoke(cli.app, ["ask", "hello", "--json"])
    text_run = runner.invoke(cli.app, ["ask", "hello"])

    # The command ends with an exit code, not with an error of its own.
    assert isinstance(envelope_run.exception, SystemExit), envelope_run.output
    assert envelope_run.exit_code != 0
    envelope = json.loads(envelope_run.stdout)
    assert envelope["error"]["submitted"] == "unknown"

    assert isinstance(text_run.exception, SystemExit), text_run.output
    assert text_run.exit_code != 0
    assert text_run.stdout.strip() == ""
    assert text_run.stderr.strip() == f"error: {envelope['error']['message']}"
    assert "not sent" not in text_run.stderr


# ---------------------------------------------------------------------------
# The deadline, at the boundary
# ---------------------------------------------------------------------------


def test_a_deadline_is_a_timeout_and_the_turn_is_not_sent(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """A turn that runs out of time is a timeout, and nothing was sent."""
    fake_chrome.hang("insert")
    page = FakePage(fake_chrome.adapter())
    channel, _opener = _wiring(page, tmp_path / "surface.lock", timeout=0.5)

    outcome = _ask(channel, json_output=True)

    assert outcome.status is RequestStatus.failed
    assert _error(outcome).kind is ErrorKind.timeout
    assert _error(outcome).submitted is Submitted.no


def test_a_late_spawn_says_the_creation_was_too_slow(
    tmp_path: Path, fake_chrome: FakeChrome, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child that comes up after its budget is a timeout that says so."""
    _slow_spawn(monkeypatch, 0.4)
    fake_chrome.hang("insert")
    page = FakePage(fake_chrome.adapter())
    channel, _opener = _wiring(page, tmp_path / "surface.lock", timeout=0.3)

    outcome = _ask(channel, json_output=True)

    assert _error(outcome).kind is ErrorKind.timeout
    assert "the creation of the child took" in _error(outcome).message


def test_a_stalled_spawn_says_the_process_was_never_created(
    tmp_path: Path, fake_chrome: FakeChrome, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A creation that never finishes is told apart from a plain deadline.

    The caller is held for the budget plus the grace, and not longer: the
    lock it holds goes with it.
    """
    _stalled_spawn(monkeypatch)
    fake_chrome.hang("insert")
    page = FakePage(fake_chrome.adapter())
    channel, _opener = _wiring(page, tmp_path / "surface.lock", timeout=0.3)

    started = time.monotonic()
    outcome = _ask(channel, json_output=True)
    elapsed = time.monotonic() - started

    assert _error(outcome).kind is ErrorKind.timeout
    assert "was never created" in _error(outcome).message
    assert elapsed < 0.3 + 0.2 + 2.0


# ---------------------------------------------------------------------------
# The cleanup, at the boundary
# ---------------------------------------------------------------------------


def test_the_cleanup_stops_only_the_child_this_invocation_started(
    tmp_path: Path, fake_chrome: FakeChrome
) -> None:
    """Our child is stopped; another invocation's child is left alone.

    The shared Chrome, the session daemon, the profile and every other
    invocation are not ours to kill. The other invocation is *running* when
    the ask starts — a process object is not a running process, so the test
    waits for it to reach its command before it claims anything about it.
    """
    fake_chrome.hang("insert", "other")
    page = FakePage(fake_chrome.adapter())
    # A budget the child can start in: the timeout has to kill a child that
    # is really running, not one that never came up (#38).
    channel, _opener = _wiring(page, tmp_path / "surface.lock", timeout=5.0)

    # Another invocation of the same binary, running at the same time.
    other = subprocess.Popen((str(fake_chrome.binary), "other"), env=dict(os.environ))
    try:
        # The other fake has really reached its command — and the pid it
        # wrote is the pid of a live process.
        _await_file(fake_chrome.pid_file("other"), other)
        assert other.poll() is None
        if os.name != "nt":
            # The wrapper execs the fake, so the pid it wrote is ours.
            assert fake_chrome.pid("other") == other.pid
            os.kill(other.pid, 0)

        outcome = _ask(channel, json_output=True)

        assert _error(outcome).kind is ErrorKind.timeout
        # Our own child was signalled and reaped: the adapter says so.
        assert "was killed" in _error(outcome).message
        # And it was really up: the fake wrote its pid before it hung.
        assert fake_chrome.pid_file("insert").exists()
        # The other invocation is not ours, and it is still running.
        assert other.poll() is None
        # The cleanup finished before the surface was given back.
        _assert_the_surface_is_free(tmp_path / "surface.lock")
    finally:
        other.kill()
        other.wait(timeout=20)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _terminal_run(
    outcome: str,
    lock_path: Path,
    fake_chrome: FakeChrome,
    monkeypatch: pytest.MonkeyPatch,
) -> CommandOutcome:
    """Run one terminal outcome through the public path."""
    page: FakePage
    if outcome == "success":
        # The fake answers with a user turn and an assistant reply, so the
        # turn really completes. The reply is taken on the first poll, so the
        # observation does not have to run its usual settling window.
        fake_chrome.reply("turns", '{"count": 1}')
        page = FakePage(fake_chrome.adapter())
        channel, _opener = _wiring(
            page, lock_path, options=SendOptions(stable_needed=1, idle_limit=1)
        )
    elif outcome == "timeout":
        fake_chrome.hang("insert")
        page = FakePage(fake_chrome.adapter())
        channel, _opener = _wiring(page, lock_path, timeout=0.5)
    elif outcome == "late_spawn":
        _slow_spawn(monkeypatch, 0.4)
        fake_chrome.hang("insert")
        page = FakePage(fake_chrome.adapter())
        channel, _opener = _wiring(page, lock_path, timeout=0.3)
    elif outcome == "stalled_spawn":
        _stalled_spawn(monkeypatch)
        fake_chrome.hang("insert")
        page = FakePage(fake_chrome.adapter())
        channel, _opener = _wiring(page, lock_path, timeout=0.3)
    elif outcome == "cancelled":
        fake_chrome.hang("turns")
        page = FakePage(fake_chrome.adapter(cancelled=lambda: page.pressed))
        channel, _opener = _wiring(page, lock_path)
    else:
        fake_chrome.fail("press")
        page = FakePage(fake_chrome.adapter())
        channel, _opener = _wiring(page, lock_path)
    return _ask(channel, json_output=True)


def _assert_the_surface_is_free(lock_path: Path) -> None:
    """The surface can be taken again, and the lock file is the very same one.

    The file is the one other tool in the family locks too: unlinking it
    would let a third process lock a *new* inode while the old holder still
    holds the old one.
    """
    assert lock_path.exists()
    inode = lock_path.stat().st_ino
    lock = SurfaceLock(lock_path, wait_limit=0.0)
    asyncio.run(lock.acquire())
    lock.release()
    assert lock_path.stat().st_ino == inode


def _slow_spawn(monkeypatch: pytest.MonkeyPatch, delay: float) -> None:
    """A child that comes up after its budget."""
    original = process_adapter._spawn

    async def slow_spawn(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(delay)
        return await original(*args, **kwargs)

    monkeypatch.setattr(process_adapter, "_spawn", slow_spawn)


def _stalled_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    """A child whose creation never finishes."""
    release = asyncio.Event()
    original = process_adapter._spawn

    async def stalled_spawn(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(process_adapter, "_spawn", stalled_spawn)
    monkeypatch.setattr(process_adapter, "SPAWN_GRACE", 0.2)


def _await_file(path: Path, process: subprocess.Popen[bytes]) -> None:
    """Wait for a file to appear, and fail loudly if the writer died."""
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        if path.exists():
            return
        if process.poll() is not None:
            raise AssertionError(f"the holder exited with {process.returncode}")
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")
