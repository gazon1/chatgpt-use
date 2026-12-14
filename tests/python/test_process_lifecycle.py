"""The process lifecycle, at OS level (issues #2 and #5).

Every test here runs a real child process — a fake `chrome-use`, written as
a small Python script — and never a real browser: nothing in this file
reaches Chrome, chatgpt.com or the user's profile, and nothing consumes
ChatGPT quota.

The children are fake on purpose: they hang, they ignore a terminate, they
fail, they speak. They are synchronised through marker files, not through
sleeps, and every test runs under an outer timeout so a regression cannot
hang CI.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.browser import process as process_adapter
from chatgpt_use.adapters.browser.process import (
    MAX_OUTPUT,
    REAP_WAIT,
    TERM_GRACE,
    ProcessCancelled,
    ProcessFailed,
    ProcessSpawnError,
    ProcessTimeout,
    run_process,
)
from chatgpt_use.domain.errors import ErrorKind, Submitted
from chatgpt_use.infrastructure.lifecycle import coordinator

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.os

#: A fake `chrome-use`. It does what the test tells it to, and nothing else.
FAKE_CHROME_USE = r'''
"""A fake chrome-use. It does what the test tells it to, and nothing else."""
import os
import signal
import subprocess
import sys
import time

mode = sys.argv[1]

#: The heartbeat of a descendant: it keeps a file growing, for as long as it
#: runs. A heartbeat that advances proves execution; the mere existence of a
#: pid does not, because a zombie is a pid without a life.
BEAT = "import sys,time\nwhile True:\n    open(sys.argv[1],'a').write('x')\n    time.sleep(0.05)\n"


def stamp():
    """Publish our pid, so the test can look for us.

    The name appears only once the number is inside it (a write to a temporary
    file and a rename): a test that sees the file must never read it empty.
    """
    if len(sys.argv) > 2:
        with open(sys.argv[2] + ".tmp", "w") as handle:
            handle.write(str(os.getpid()))
        os.replace(sys.argv[2] + ".tmp", sys.argv[2])


if mode == "hang":
    stamp()
    while True:
        time.sleep(0.05)
elif mode == "ignore-term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    stamp()
    while True:
        time.sleep(0.05)
elif mode == "fail":
    sys.stderr.write("chrome-use: the tab did not load\n")
    sys.exit(3)
elif mode == "speak":
    sys.stdout.write("hello from the child\n")
    sys.stderr.write("a warning\n")
elif mode == "flood":
    # Eight MiB of output: twice what we are willing to keep.
    block = "x" * 65536
    for _ in range(128):
        sys.stdout.write(block)
    sys.stdout.flush()
elif mode == "flood-stderr":
    # The same flood, on the other pipe: each stream has its own cap.
    block = "y" * 65536
    for _ in range(128):
        sys.stderr.write(block)
    sys.stderr.flush()
elif mode == "echo-arg":
    sys.stdout.write(sys.argv[2] + "\n")
elif mode == "leave-pipe":
    # We exit at once, but a descendant keeps our stdout and stderr open.
    # The pipes stay open after we are gone, so a reader that waits for the
    # end of the output is waiting for something that is not us.
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    if len(sys.argv) > 2:
        with open(sys.argv[2] + ".tmp", "w") as handle:
            handle.write(str(child.pid))
        os.replace(sys.argv[2] + ".tmp", sys.argv[2])
    sys.exit(0)
elif mode == "hang-with-descendant":
    # We hang, and we leave a descendant behind. The descendant keeps a
    # heartbeat file growing: a heartbeat that advances proves the process is
    # running, which a zombie cannot do.
    child = subprocess.Popen(
        [sys.executable, "-c", BEAT, sys.argv[3]],
    )
    if len(sys.argv) > 2:
        with open(sys.argv[2] + ".tmp", "w") as handle:
            handle.write(str(child.pid))
        os.replace(sys.argv[2] + ".tmp", sys.argv[2])
    while True:
        time.sleep(0.05)
'''


def _script(tmp_path: Path) -> Path:
    """The fake executable, on disk."""
    path = tmp_path / "fake_chrome_use.py"
    path.write_text(FAKE_CHROME_USE)
    return path


#: A parent process: it runs one child under a deadline, and it is the
#: parent — not the child — that gets the signal.
PARENT = r'''
"""A parent process that runs one child under a deadline."""
import asyncio
import sys

from chatgpt_use.adapters.browser.process import run_process
from chatgpt_use.infrastructure.lifecycle import coordinator


async def main():
    async with coordinator.running():
        await run_process([sys.executable, sys.argv[1], "hang", sys.argv[2]], timeout=60)


asyncio.run(main())
'''


#: A parent process that runs two children at once: one that finishes right
#: away, and one that hangs. The short one gives the signal handler back
#: while the other still owns a child — the handler belongs to the process,
#: not to a run.
PARENT_TWO = r'''
"""A parent process that runs two children at once."""
import asyncio
import sys

from chatgpt_use.adapters.browser.process import run_process
from chatgpt_use.infrastructure.lifecycle import coordinator


async def main():
    async with coordinator.running():
        short = asyncio.create_task(
            run_process([sys.executable, sys.argv[1], "speak"], timeout=60)
        )
        hanging = asyncio.create_task(
            run_process([sys.executable, sys.argv[1], "hang", sys.argv[2]], timeout=60)
        )
        await short
        # The short run is over. The hanging run still owns a child, and the
        # signal handler is still ours: it belongs to the process.
        with open(sys.argv[3], "w") as handle:
            handle.write("done")
        await hanging


asyncio.run(main())
'''


#: A parent process that is signalled while its child is being created. The
#: creation is held open on purpose, so the signal lands in the one moment
#: where the parent holds a process it cannot yet stop.
PARENT_SPAWN_RACE = r'''
"""A parent process that is signalled while its child is being created."""
import asyncio
import os
import sys

from chatgpt_use.adapters.browser import process as adapter
from chatgpt_use.adapters.browser.process import run_process
from chatgpt_use.infrastructure.lifecycle import coordinator

spawn = adapter._spawn
settle = adapter._settle


async def slow_spawn(args, *, env, cwd, give_up_at=None):
    """Hold the creation open until the test lets it through."""
    with open(sys.argv[4], "w") as handle:
        handle.write("pending")
    while not os.path.exists(sys.argv[5]):
        await asyncio.sleep(0.02)
    proc = await spawn(args, env=env, cwd=cwd)
    with open(sys.argv[3] + ".tmp", "w") as handle:
        handle.write(str(proc.pid))
    os.replace(sys.argv[3] + ".tmp", sys.argv[3])
    return proc


async def noted_settle(task):
    """Say that the cancellation reached the creation."""
    with open(sys.argv[6], "w") as handle:
        handle.write("cancelled")
    return await settle(task)


adapter._spawn = slow_spawn
adapter._settle = noted_settle


async def main():
    async with coordinator.running():
        await run_process([sys.executable, sys.argv[1], "hang", sys.argv[2]], timeout=60)


asyncio.run(main())
'''


#: A parent that owns its own shutdown, the way a server or an MCP host does.
#: Its handler has to run — and only after the child it owns is gone.
PARENT_HOST = r'''
"""A parent with a shutdown policy of its own."""
import asyncio
import os
import signal
import sys

from chatgpt_use.adapters.browser.process import run_process
from chatgpt_use.infrastructure.lifecycle import coordinator


def host_shutdown(signum, frame):
    """The host's own shutdown: it runs once the children are stopped.

    What it leaves behind is the proof: the pid of the child the run owned,
    and whether that process was still alive when the handler ran.
    """
    children = [task for task in coordinator._tasks if task is not None]
    pid = int(open(sys.argv[2]).read())
    alive = True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        alive = False
    with open(sys.argv[3], "w") as handle:
        handle.write(f"{signum} {len(children)} {alive}")
    raise SystemExit(0)


async def main():
    signal.signal(signal.SIGTERM, host_shutdown)
    async with coordinator.running():
        await run_process([sys.executable, sys.argv[1], "hang", sys.argv[2]], timeout=60)


asyncio.run(main())
'''


#: A parent holding the disposition with no child of its own: the moment
#: between two runs.
PARENT_IDLE = r'''
"""A parent that owns SIGTERM while it owns no child."""
import asyncio
import signal
import sys

from chatgpt_use.infrastructure.lifecycle import coordinator


def host_shutdown(signum, frame):
    """The host's own shutdown: no child to wait for."""
    with open(sys.argv[1], "w") as handle:
        handle.write(str(signum))
    raise SystemExit(0)


async def main():
    signal.signal(signal.SIGTERM, host_shutdown)
    async with coordinator.running():
        with open(sys.argv[1] + ".ready", "w") as handle:
            handle.write("idle")
        await asyncio.Event().wait()


asyncio.run(main())
'''


#: A parent that never runs the lifecycle owner: a library user. No bridge,
#: and the child is left behind — the documented boundary (§1.2).
PARENT_NO_OWNER = r'''
"""A parent that never takes the signal: a library user."""
import asyncio
import sys

from chatgpt_use.adapters.browser.process import run_process


async def main():
    await run_process([sys.executable, sys.argv[1], "hang", sys.argv[2]], timeout=60)


asyncio.run(main())
'''


def _run[T](coro: Coroutine[Any, Any, T], seconds: float = 30) -> T:
    """Run a coroutine under an outer timeout, so a regression cannot hang CI."""
    return asyncio.run(asyncio.wait_for(coro, seconds))


async def _await_file(path: Path, seconds: float = 20) -> None:
    """Wait for a marker file. The wait is bounded."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


def _still_running(pid: int) -> bool:
    """Is the process still there?

    POSIX asks the kernel; Windows asks for the process handle and reads its
    exit code — `os.kill(pid, 0)` is not a query on Windows, it terminates
    the process, which is the opposite of what this function is for.

    This is a question about existence, not about life: a zombie answers
    "yes". Where a life has to be proved, the test watches a heartbeat.
    """
    if os.name == "nt":
        return _still_running_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _still_running_windows(pid: int) -> bool:
    """Is the process still there? Windows: the exit code says."""
    import ctypes
    from ctypes import wintypes

    # Windows only: this branch never runs on the Linux CI, and ctypes
    # has no WinDLL on a POSIX platform.
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # ty: ignore[missing-attribute]
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    process_query_limited_information = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        # It is gone: there is nothing left to ask.
        return False
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _kill(pid: int) -> None:
    """Stop a process we started, wherever it is."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=30,
            check=False,
        )
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


def test_a_hung_child_times_out_within_the_deadline_plus_the_grace(tmp_path: Path) -> None:
    """A wedged chrome-use is stopped by the deadline, not by patience."""
    script = _script(tmp_path)
    started = time.monotonic()
    with pytest.raises(ProcessTimeout) as caught:
        _run(run_process([sys.executable, str(script), "hang"], timeout=1.0))
    elapsed = time.monotonic() - started

    assert caught.value.kind is ErrorKind.timeout
    # The deadline, the terminate grace and the reap wait, plus a second of
    # scheduling tolerance. The outer timeout above is the real safeguard.
    assert elapsed < 1.0 + TERM_GRACE + REAP_WAIT + 1
    # The child was reaped: asyncio only knows the status after the wait.
    assert caught.value.returncode is not None
    if os.name != "nt":
        assert caught.value.returncode == -signal.SIGTERM


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM to ignore")
def test_a_child_that_ignores_terminate_is_killed_and_reaped(
    tmp_path: Path, wait_for_file: Callable[..., None]
) -> None:
    """A child that shrugs off the terminate gets the kill, and is reaped."""
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()
    with pytest.raises(ProcessTimeout) as caught:
        _run(run_process([sys.executable, str(script), "ignore-term", str(pid_file)], timeout=3.0))
    elapsed = time.monotonic() - started

    assert caught.value.returncode == -signal.SIGKILL
    assert elapsed < 3.0 + TERM_GRACE + REAP_WAIT + 1
    wait_for_file(pid_file)
    assert not _still_running(int(pid_file.read_text()))


def test_a_cancelled_caller_cleans_the_child_up_and_the_cancellation_propagates(
    tmp_path: Path,
) -> None:
    """Cancelling the caller stops the child and the cancellation survives."""
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"

    async def scenario() -> int:
        task = asyncio.create_task(
            run_process([sys.executable, str(script), "hang", str(pid_file)], timeout=60)
        )
        await _await_file(pid_file)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return int(pid_file.read_text())

    pid = _run(scenario())
    assert not _still_running(pid)


def test_a_second_cancellation_does_not_skip_the_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation during the cleanup does not leave the child running.

    The child ignores the terminate, so the cleanup takes its whole grace
    period: that is the window in which a second cancellation arrives, and it
    must not cut the reaping short.

    The window is entered when the child is asked to stop, not after a
    guessed pause: the test watches for the terminate itself.
    """
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"
    cleanup_started = tmp_path / "cleanup.started"
    original_terminate = asyncio.subprocess.Process.terminate

    def marked_terminate(self: asyncio.subprocess.Process) -> None:
        # The cleanup has started when the child is asked to stop.
        cleanup_started.write_text(str(self.pid))
        original_terminate(self)

    monkeypatch.setattr(asyncio.subprocess.Process, "terminate", marked_terminate)

    async def scenario() -> int:
        task = asyncio.create_task(
            run_process([sys.executable, str(script), "ignore-term", str(pid_file)], timeout=60)
        )
        await _await_file(pid_file)
        task.cancel()  # the first cancellation: the cleanup starts
        await _await_file(cleanup_started)  # the cleanup is running
        task.cancel()  # the second one, in the middle of it
        with pytest.raises(asyncio.CancelledError):
            await task
        return int(pid_file.read_text())

    pid = _run(scenario())
    assert not _still_running(pid)


def test_the_cancel_flag_stops_a_running_child(tmp_path: Path) -> None:
    """The cancel flag is polled while the child runs."""
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"

    with pytest.raises(ProcessCancelled) as caught:
        _run(
            run_process(
                [sys.executable, str(script), "hang", str(pid_file)],
                timeout=60,
                cancelled=pid_file.exists,
            )
        )

    assert caught.value.kind is ErrorKind.cancelled
    # The adapter killed the child; it cannot know whether the prompt it
    # carried had already reached ChatGPT. It says so instead of guessing.
    assert caught.value.submitted is Submitted.unknown
    assert "nothing was sent" not in caught.value.message
    assert not _still_running(int(pid_file.read_text()))


def test_the_deadline_covers_the_output_collection(tmp_path: Path) -> None:
    """The deadline ends a run whose pipes outlive the child.

    A child that exits but leaves a descendant holding its stdout and stderr
    has not finished: our reader waits for the pipes to close, and only the
    deadline ends that wait.
    """
    script = _script(tmp_path)
    pid_file = tmp_path / "grandchild.pid"
    started = time.monotonic()
    try:
        with pytest.raises(ProcessTimeout):
            _run(
                run_process([sys.executable, str(script), "leave-pipe", str(pid_file)], timeout=1.0)
            )
        elapsed = time.monotonic() - started

        assert elapsed < 1.0 + TERM_GRACE + REAP_WAIT + 2
    finally:
        if pid_file.exists():
            _kill(int(pid_file.read_text()))


def test_the_cleanup_stops_our_child_and_leaves_its_descendant_alone(tmp_path: Path) -> None:
    """The deadline stops the child we started, and nothing below it.

    The descendant is in the same process group as the child, so a cleanup
    that signalled the group instead of the child would take it with it — and
    with it the browser daemon, if `chrome-use` had started one.

    The proof is the descendant's heartbeat, not its pid: a heartbeat that
    keeps advancing means the process is running, and a pid that is merely
    there means nothing — a zombie has a pid and no life.
    """
    script = _script(tmp_path)
    pid_file = tmp_path / "grandchild.pid"
    beat = tmp_path / "beat"
    try:
        with pytest.raises(ProcessTimeout):
            _run(
                run_process(
                    [sys.executable, str(script), "hang-with-descendant", str(pid_file), str(beat)],
                    timeout=1.0,
                )
            )
        # The heartbeat keeps advancing after the deadline: the descendant
        # is still running.
        _wait_for_growth(beat)
    finally:
        if pid_file.exists():
            _kill(int(pid_file.read_text()))
            _wait_for_stop(beat)


async def _await(created: list[asyncio.subprocess.Process], seconds: float = 20) -> None:
    """Wait for the late child to exist. The wait is bounded."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if created:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the late child never appeared")


async def _await_reaped(proc: asyncio.subprocess.Process, seconds: float = 20) -> None:
    """Wait for the abandoned child to be reaped. The wait is bounded.

    The cleanup runs on a task of its own: the caller is already gone, so
    the test waits on the child's status rather than on the caller.
    """
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if proc.returncode is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the late child was never reaped")


def _wait_for_growth(path: Path, seconds: float = 20) -> None:
    """Wait until the file grows. The wait is bounded."""
    size = path.stat().st_size if path.exists() else 0
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size > size:
            return
        time.sleep(0.02)
    raise AssertionError(f"{path} never grew")


def _wait_for_stop(path: Path, seconds: float = 20) -> None:
    """Wait until the file stops growing. The wait is bounded."""
    deadline = time.monotonic() + seconds
    last = path.stat().st_size if path.exists() else 0
    stable = time.monotonic()
    while time.monotonic() < deadline:
        size = path.stat().st_size if path.exists() else 0
        if size != last:
            last = size
            stable = time.monotonic()
        elif time.monotonic() - stable > 0.5:
            return
        time.sleep(0.05)
    raise AssertionError(f"{path} kept growing")


def test_a_broken_cancel_callback_still_stops_the_child(
    tmp_path: Path, wait_for_file: Callable[..., None]
) -> None:
    """A callback that raises must not leave the child running.

    The callback belongs to the caller, so it can fail. When it does, the
    child still has to be stopped: it would otherwise keep working on the
    shared browser after this invocation is gone.
    """
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"

    def broken() -> bool:
        # The child is up by now, so the raise is deterministic.
        if pid_file.exists():
            raise RuntimeError("the cancel marker cannot be read")
        return False

    with pytest.raises(RuntimeError):
        _run(
            run_process(
                [sys.executable, str(script), "hang", str(pid_file)],
                timeout=60,
                cancelled=broken,
            )
        )

    wait_for_file(pid_file)
    assert not _still_running(int(pid_file.read_text()))


def test_a_timeout_does_not_claim_it_killed_a_child_that_had_already_exited(
    tmp_path: Path,
) -> None:
    """The message says what happened, not what would be nice to say.

    A child that exits on its own and leaves a descendant holding its pipes
    is stopped by the deadline, but it was never signalled: saying it was
    killed would be a claim about a signal nobody sent.
    """
    script = _script(tmp_path)
    pid_file = tmp_path / "grandchild.pid"
    try:
        with pytest.raises(ProcessTimeout) as caught:
            _run(
                run_process([sys.executable, str(script), "leave-pipe", str(pid_file)], timeout=1.0)
            )

        assert "had already exited" in caught.value.message
        assert "was killed" not in caught.value.message
    finally:
        if pid_file.exists():
            _kill(int(pid_file.read_text()))


def test_a_result_that_arrives_after_the_deadline_is_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deadline is the wall clock, and it is checked when the result is taken.

    A quick child in a late event loop still misses the deadline: the run did
    not finish in time, whatever the child itself did.
    """
    script = _script(tmp_path)

    async def late_wait(fs: Any, *, timeout: Any = None) -> tuple[set[Any], set[Any]]:
        # The child finishes, but the loop only wakes up after the deadline.
        await asyncio.gather(*fs)
        await asyncio.sleep(0.3)
        return set(fs), set()

    monkeypatch.setattr(asyncio, "wait", late_wait)

    with pytest.raises(ProcessTimeout):
        _run(run_process([sys.executable, str(script), "speak"], timeout=0.2))


def test_a_child_that_cannot_be_confirmed_reaped_is_said_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cleanup that cannot prove the child is gone does not claim it is.

    The kill is not a promise: if the child does not come back, the report
    says that it may still be running instead of saying that it was killed.
    """
    script = _script(tmp_path)

    async def never_returns(self: asyncio.subprocess.Process) -> int:
        # The exit status never arrives, so the child cannot be confirmed.
        await asyncio.Event().wait()
        return 0

    monkeypatch.setattr(asyncio.subprocess.Process, "wait", never_returns)
    # And the status stays unknown: a kill that does not take effect leaves
    # the child running, and that is what the report has to say.
    monkeypatch.setattr(asyncio.subprocess.Process, "returncode", property(lambda self: None))
    monkeypatch.setattr(process_adapter, "TERM_GRACE", 0.05)
    monkeypatch.setattr(process_adapter, "REAP_WAIT", 0.05)

    with pytest.raises(ProcessTimeout) as caught:
        _run(run_process([sys.executable, str(script), "hang"], timeout=0.2))

    assert caught.value.returncode is None
    assert "could not be confirmed reaped" in caught.value.message


def test_a_deadline_that_is_not_a_number_of_seconds_is_refused() -> None:
    """A deadline that never expires is a mistake, and it is refused.

    `inf` would wait forever and `nan` compares false against everything:
    both would turn the deadline off without saying so.
    """
    for timeout in (float("inf"), float("nan"), -float("inf")):
        with pytest.raises(ValueError):
            _run(run_process([sys.executable, "-c", "pass"], timeout=timeout))


def test_an_argument_with_a_null_byte_is_a_spawn_failure(tmp_path: Path) -> None:
    """A bad argument vector is a typed failure, not a raw ValueError."""
    with pytest.raises(ProcessSpawnError) as caught:
        _run(run_process([str(tmp_path / "prog\0ram")], timeout=20))

    assert caught.value.kind is ErrorKind.error


def test_an_unrelated_browser_process_survives_a_timeout(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """The shared browser is not collateral damage of our own deadline."""
    script = _script(tmp_path)
    bystander = child(
        [sys.executable, str(script), "hang"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        with pytest.raises(ProcessTimeout):
            _run(run_process([sys.executable, str(script), "hang"], timeout=1.0))
        assert bystander.poll() is None, "the bystander process was killed"
    finally:
        bystander.kill()
        bystander.wait(timeout=20)


def test_a_child_that_exits_non_zero_keeps_its_stderr_and_exit_code(tmp_path: Path) -> None:
    """A failed chrome-use says what it said, and exits with what it exited."""
    script = _script(tmp_path)
    with pytest.raises(ProcessFailed) as caught:
        _run(run_process([sys.executable, str(script), "fail"], timeout=20))

    assert caught.value.returncode == 3
    assert "the tab did not load" in caught.value.stderr
    assert caught.value.kind is ErrorKind.error


def test_a_finished_child_keeps_its_output_and_exit_code(tmp_path: Path) -> None:
    """The normal path is unchanged: the output and the status are kept."""
    script = _script(tmp_path)
    result = _run(run_process([sys.executable, str(script), "speak"], timeout=20))

    assert result.exit_code == 0
    assert "hello from the child" in result.stdout
    assert "a warning" in result.stderr


def test_a_runaway_child_cannot_eat_our_memory(tmp_path: Path) -> None:
    """A child that floods its pipe is drained, and only 4 MiB is kept.

    The cap has to bound the memory we use, not just the text we hand on:
    the child's output is drained and dropped, so it never blocks on a full
    pipe either.
    """
    script = _script(tmp_path)
    result = _run(run_process([sys.executable, str(script), "flood"], timeout=60))

    assert len(result.stdout) <= MAX_OUTPUT + 64
    assert "the output was cut at 4 MiB" in result.stdout


def test_a_runaway_child_cannot_eat_our_memory_on_stderr(tmp_path: Path) -> None:
    """The cap is per stream: a flood on stderr is capped just as stdout is.

    The cap has to hold for each pipe on its own. If only stdout were capped,
    a noisy stderr could still fill our memory.
    """
    script = _script(tmp_path)
    result = _run(run_process([sys.executable, str(script), "flood-stderr"], timeout=60))

    assert len(result.stderr) <= MAX_OUTPUT + 64
    assert "the output was cut at 4 MiB" in result.stderr
    # The child ran to its end: the flood was drained, not blocked on a full
    # pipe, and the other stream was left alone.
    assert result.exit_code == 0
    assert result.stdout == ""


def test_the_deadline_covers_the_creation_of_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A child that is started late does not get a fresh budget.

    The deadline belongs to the invocation, not to the moment the child
    happens to be up: a slow start must not buy the child the whole timeout
    again, and a child that is started after the budget is gone must be
    stopped at once.
    """
    script = _script(tmp_path)
    original_spawn = process_adapter._spawn
    started: list[Any] = []

    async def slow_spawn(*args: Any, **kwargs: Any) -> Any:
        # The start is slow: the budget is spent before the child is up.
        await asyncio.sleep(0.4)
        proc = await original_spawn(*args, **kwargs)
        started.append(proc)
        return proc

    monkeypatch.setattr(process_adapter, "_spawn", slow_spawn)

    # The child finishes on its own, at once. It still is a timeout: the
    # budget was gone before it was up, and a deadline is not renewed by a
    # slow start.
    with pytest.raises(ProcessTimeout) as caught:
        _run(run_process([sys.executable, str(script), "speak"], timeout=0.2))

    # The child was started and then stopped: it does not outlive the run.
    assert started, "the child was never started"
    assert started[0].returncode is not None
    # The overrun is said out loud, and it does not claim the budget held.
    assert "the creation of the child took" in str(caught.value)
    assert "under budget" not in str(caught.value)


def test_a_stalled_creation_cannot_hold_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A creation that never finishes does not hold the caller past its grace.

    The global ChatGPT lock is released only when the call returns, so a
    shielded creation that never comes back would hold the lock forever. The
    caller returns within the budget plus `SPAWN_GRACE` instead (#38), and
    the child that appears afterwards is still stopped — ownership does not
    end with the caller's patience.

    Everything happens in one event loop on purpose: the abandoned creation
    lives in it, and closing the loop would cancel the creation rather than
    the child.
    """
    script = _script(tmp_path)
    release = asyncio.Event()
    created: list[asyncio.subprocess.Process] = []
    original_spawn = process_adapter._spawn

    async def stalled_spawn(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        proc = await original_spawn(*args, **kwargs)
        created.append(proc)
        return proc

    monkeypatch.setattr(process_adapter, "_spawn", stalled_spawn)
    monkeypatch.setattr(process_adapter, "SPAWN_GRACE", 0.3)

    async def scenario() -> ProcessTimeout:
        started = time.monotonic()
        with pytest.raises(ProcessTimeout) as caught:
            await run_process([sys.executable, str(script), "hang"], timeout=0.2)
        elapsed = time.monotonic() - started
        # The bound: the budget plus the grace, plus scheduling tolerance.
        assert elapsed < 0.2 + 0.3 + 1.0
        assert created == [], "the caller waited for a creation it had given up on"

        # The creation is still running; the child it produces is stopped as
        # soon as it exists, by a cleanup of its own.
        release.set()
        await _await(created)
        await _await_reaped(created[0])
        return caught.value

    error = _run(scenario(), seconds=60)

    # A stalled creation is told apart from an ordinary deadline.
    assert "was never created" in error.message
    # And it does not guess: a child may yet appear and act before it is
    # stopped, so the adapter says it does not know.
    assert error.submitted is Submitted.unknown
    assert created[0].returncode is not None


def test_a_shutdown_waits_for_the_child_of_an_abandoned_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host's shutdown does not run over a late child.

    The caller returns on time when a creation stalls, but the child that
    creation produces is still ours (#38). If the abandoned cleanup were only
    scheduled, the parent could run its shutdown — or die of the signal — and
    exit the event loop before the child was stopped, leaving it driving the
    shared browser with nobody watching. That is the one outcome the whole
    lifecycle layer exists to prevent.

    The cleanup is held open on purpose, so the window is deterministic: while
    it is in flight the shutdown must not run, and the moment it is done the
    shutdown runs — on a child that is already gone.
    """
    script = _script(tmp_path)
    release = asyncio.Event()
    cleanup_open = asyncio.Event()
    created: list[asyncio.subprocess.Process] = []
    order: list[str] = []
    original_spawn = process_adapter._spawn
    original_stop = process_adapter._stop

    async def stalled_spawn(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        proc = await original_spawn(*args, **kwargs)
        created.append(proc)
        return proc

    async def held_stop(proc: Any, collect: Any) -> Any:
        # The cleanup is in flight, and it stays there until the test says so.
        await cleanup_open.wait()
        order.append("child-reaped")
        return await original_stop(proc, collect)

    monkeypatch.setattr(process_adapter, "_spawn", stalled_spawn)
    monkeypatch.setattr(process_adapter, "_stop", held_stop)
    monkeypatch.setattr(process_adapter, "SPAWN_GRACE", 0.3)

    def host_shutdown(signum: int, frame: Any) -> None:
        order.append("host")
        # What the host sees when its own shutdown finally runs.
        reaped = bool(created) and created[0].returncode is not None
        order.append("host-child-reaped" if reaped else "host-over-live-child")

    async def scenario() -> None:
        previous = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, host_shutdown)
        try:
            async with coordinator.running():
                with pytest.raises(ProcessTimeout):
                    await run_process([sys.executable, str(script), "hang"], timeout=0.2)
                # The caller returned on time; the creation is still pending.
                assert created == []

                # The child appears, and its cleanup is registered and held.
                release.set()
                await _await(created)
                for _ in range(500):
                    if coordinator._deferred:
                        break
                    await asyncio.sleep(0.02)
                assert coordinator._deferred, "the abandoned child is not owned"

                # A shutdown asked for now must wait for that cleanup.
                coordinator._on_term(signal.SIGTERM, None)
                for _ in range(25):
                    await asyncio.sleep(0.02)
                assert order == [], f"the host shut down over its child: {order}"

                # Let the cleanup finish: only then may the host shut down.
                cleanup_open.set()
                for _ in range(500):
                    if "host-child-reaped" in order:
                        break
                    await asyncio.sleep(0.02)
        finally:
            signal.signal(signal.SIGTERM, previous)

    _run(scenario(), seconds=60)

    assert "child-reaped" in order, order
    assert order[-2:] == ["host", "host-child-reaped"], order
    assert created[0].returncode is not None
    assert coordinator._deferred == set()


def test_the_hold_does_not_end_before_the_abandoned_child_is_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`running()` gives nothing back while a late child is still ours.

    The exit of the lifecycle hold is the last moment the event loop is alive.
    If it restored the host's disposition and let the loop close while an
    abandoned creation was still in flight, the parent would go away and the
    child it produced would survive — the defect the deferred cleanup exists
    to close, one level up. So the hold drains first.

    This is the CLI's actual shape: an async hold around the host's work, and
    a caller that gives up on a stalled creation inside it.
    """
    script = _script(tmp_path)
    release = asyncio.Event()
    cleanup_open = asyncio.Event()
    created: list[asyncio.subprocess.Process] = []
    order: list[str] = []
    original_spawn = process_adapter._spawn
    original_stop = process_adapter._stop

    async def stalled_spawn(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        proc = await original_spawn(*args, **kwargs)
        created.append(proc)
        return proc

    async def held_stop(proc: Any, collect: Any) -> Any:
        await cleanup_open.wait()
        order.append("child-reaped")
        return await original_stop(proc, collect)

    monkeypatch.setattr(process_adapter, "_spawn", stalled_spawn)
    monkeypatch.setattr(process_adapter, "_stop", held_stop)
    monkeypatch.setattr(process_adapter, "SPAWN_GRACE", 0.3)

    async def scenario() -> None:
        async with coordinator.running():
            with pytest.raises(ProcessTimeout):
                await run_process([sys.executable, str(script), "hang"], timeout=0.2)
            assert created == []
            # The late child appears while the hold is still up.
            release.set()
            await _await(created)
            for _ in range(500):
                if coordinator._deferred:
                    break
                await asyncio.sleep(0.02)
            assert coordinator._deferred, "the abandoned child is not owned"

            async def release_soon() -> None:
                await asyncio.sleep(0.2)
                order.append("releasing")
                cleanup_open.set()

            # Held: the loop may finish this before the hold's exit, and an
            # unreferenced task can be collected while it still has work.
            releasing = asyncio.ensure_future(release_soon())

        # The hold is over. It must have waited: the child is stopped, and it
        # waited for it rather than letting the loop close first.
        await releasing
        assert "child-reaped" in order, order
        assert created[0].returncode is not None
        assert coordinator._deferred == set()
        # And only now is the disposition the host's again.
        assert coordinator._installed is False

    _run(scenario(), seconds=60)


def test_a_cancelled_run_does_not_wait_out_a_stalled_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A cancellation during a stalled creation is bounded too.

    The run is cancelled by a SIGTERM, and the creation is the one wait that
    cannot be interrupted without losing the child. Waiting it out would hold
    the shutdown — and the global lock behind it — for as long as the creation
    takes, which is the hole #38 was opened to close. So the cancellation is
    given the same bound: a creation that finishes inside it is stopped and
    reaped before the cancellation continues, and one that does not is handed
    to the background cleanup.
    """
    script = _script(tmp_path)
    release = asyncio.Event()
    created: list[asyncio.subprocess.Process] = []
    original_spawn = process_adapter._spawn

    async def stalled_spawn(*args: Any, **kwargs: Any) -> Any:
        await release.wait()
        proc = await original_spawn(*args, **kwargs)
        created.append(proc)
        return proc

    monkeypatch.setattr(process_adapter, "_spawn", stalled_spawn)
    monkeypatch.setattr(process_adapter, "SPAWN_GRACE", 0.3)

    async def scenario() -> None:
        task = asyncio.ensure_future(run_process([sys.executable, str(script), "hang"], timeout=60))
        # The creation is under way and held open.
        while not created and not task.done():
            await asyncio.sleep(0.02)
            break
        await asyncio.sleep(0.1)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        elapsed = time.monotonic() - started
        # The bound: the grace, plus scheduling tolerance. Without it this
        # wait is as long as the creation, which is the defect.
        assert elapsed < 0.3 + 1.0, f"the cancellation waited {elapsed:.1f}s for the creation"

        # The late child is still ours: it is stopped and reaped.
        release.set()
        await _await(created)
        await _await_reaped(created[0])
        assert created[0].returncode is not None

    _run(scenario(), seconds=60)

    # The coordinator is clean: the cancelled run gave its registration back.
    assert coordinator._tasks == []


def test_a_child_that_cannot_be_started_is_its_own_error(tmp_path: Path) -> None:
    """A missing program is a spawn failure, not a timeout."""
    with pytest.raises(ProcessSpawnError) as caught:
        _run(run_process([str(tmp_path / "no-such-program")], timeout=20))

    assert caught.value.kind is ErrorKind.error


def test_a_command_string_is_refused() -> None:
    """There is no shell: the caller passes arguments, not a command line."""
    with pytest.raises(TypeError):
        _run(run_process("chrome-use --session chatgpt-web", timeout=20))


def test_the_arguments_are_not_read_as_shell_syntax(tmp_path: Path) -> None:
    """What looks like shell syntax reaches the child as plain text."""
    script = _script(tmp_path)
    result = _run(run_process([sys.executable, str(script), "echo-arg", "a; rm -rf /"], timeout=20))

    assert result.stdout.strip() == "a; rm -rf /"


def test_an_independent_invocation_survives_another_ones_timeout(tmp_path: Path) -> None:
    """Two runs at once: the timeout of one does not touch the other.

    The cleanup stops the child it started — that exact process, not a name
    and not a group — so another invocation's child keeps running.
    """
    script = _script(tmp_path)
    mine = tmp_path / "mine.pid"
    theirs = tmp_path / "theirs.pid"

    async def scenario() -> None:
        other = asyncio.ensure_future(
            run_process([sys.executable, str(script), "hang", str(theirs)], timeout=60)
        )
        try:
            with pytest.raises(ProcessTimeout):
                await run_process([sys.executable, str(script), "hang", str(mine)], timeout=1.0)
            await _await_file(theirs)
            assert _still_running(int(theirs.read_text()))
        finally:
            other.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await other

    _run(scenario())

    # Our own child is gone, and so is theirs — by their own cleanup.
    assert not _still_running(int(mine.read_text()))
    assert not _still_running(int(theirs.read_text()))


def test_a_keyboard_interrupt_stops_the_child(
    tmp_path: Path, wait_for_file: Callable[..., None]
) -> None:
    """A Ctrl-C that reaches the run stops the child.

    An interrupt is not an `Exception`: a cleanup that caught only those
    would leave the child running on the shared browser after the parent had
    unwound.
    """
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"

    def interrupted() -> bool:
        if pid_file.exists():
            raise KeyboardInterrupt
        return False

    with pytest.raises(KeyboardInterrupt):
        _run(
            run_process(
                [sys.executable, str(script), "hang", str(pid_file)],
                timeout=60,
                cancelled=interrupted,
            )
        )

    wait_for_file(pid_file)
    assert not _still_running(int(pid_file.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
def test_a_run_says_what_it_owns_before_the_child_is_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is registered before the child exists, not after it.

    There is one moment when the parent holds a running process it cannot
    yet stop: between the creation of the child and the reference to it. A
    SIGTERM that lands there must find a registered run — otherwise the
    handler has nothing to cancel and the child drives the shared browser
    with nobody watching.

    The check is made where it matters: inside the creation itself.
    """
    seen: list[object] = []
    original = process_adapter._spawn

    async def spy(args: tuple[str, ...], *, env: Any, cwd: Any) -> Any:
        seen.append(signal.getsignal(signal.SIGTERM))
        assert coordinator._tasks, "the run was not registered while the child was created"
        return await original(args, env=env, cwd=cwd)

    monkeypatch.setattr(process_adapter, "_spawn", spy)
    script = _script(tmp_path)

    async def scenario() -> None:
        async with coordinator.running():
            await run_process([sys.executable, str(script), "speak"], timeout=10)

    _run(scenario())

    assert seen, "the child was never created"
    assert seen[0] is not signal.SIG_DFL, "the handler was not up while the child was created"
    # And the disposition is the host's again once the work is over.
    assert coordinator._tasks == []


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
def test_the_adapter_installs_no_signal_handler_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subprocess adapter does not decide how the process ends (#36).

    A run outside the lifecycle owner keeps whatever disposition the host
    has: the adapter neither installs, replaces nor restores one. That is
    what lets a host own its own shutdown — and it is why a run that does not
    use the owner has no bridge (`test_a_parent_without_the_owner_leaves_its_child_behind`).
    """
    script = _script(tmp_path)
    before = signal.getsignal(signal.SIGTERM)
    # The adapter does not even reach for the signals of the process.
    assert not hasattr(process_adapter, "signal"), "the adapter imports the signals"

    _run(run_process([sys.executable, str(script), "speak"], timeout=10))

    assert signal.getsignal(signal.SIGTERM) is before


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
def test_the_hosts_own_handler_runs_after_the_children_are_stopped(
    tmp_path: Path, wait_for_file: Callable[..., None], child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A host that owns its shutdown keeps it, and the child is stopped first.

    The reason the signal belongs to the lifecycle layer and not to the
    adapter: a server, an MCP host, anything embedded has a handler of its
    own, and it has to run. It runs *after* the child is gone — the order is
    the whole point.
    """
    script = _script(tmp_path)
    parent_script = tmp_path / "parent_host.py"
    parent_script.write_text(PARENT_HOST)
    pid_file = tmp_path / "child.pid"
    host_ran = tmp_path / "host.ran"
    parent = child(
        [sys.executable, str(parent_script), str(script), str(pid_file), str(host_ran)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for_file(pid_file)
        child_pid = int(pid_file.read_text())

        parent.send_signal(signal.SIGTERM)

        # The host's own handler ran, so the process ended its own way.
        assert parent.wait(timeout=30) == 0
        assert host_ran.exists(), "the host's shutdown handler never ran"
        # The order the contract promises: no run still owns a child, and the
        # child is already gone, when the host's handler runs.
        signum, owned, alive = host_ran.read_text().split()
        assert signum == str(signal.SIGTERM)
        assert owned == "0", "the host shut down while a run still owned a child"
        assert alive == "False", "the host shut down over its child's head"
        assert not _still_running(child_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=20)
        if pid_file.exists():
            _kill(int(pid_file.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
def test_a_signal_with_no_owned_child_is_not_swallowed(
    tmp_path: Path, wait_for_file: Callable[..., None], child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A SIGTERM between two runs reaches the host instead of vanishing.

    The owner holds the disposition for the length of the host's work, so
    there are moments when no run owns a child. A signal in such a moment has
    nothing to stop and must not be swallowed while the process goes on: it
    shuts the host down — its own handler if it has one.
    """
    parent_script = tmp_path / "parent_idle.py"
    parent_script.write_text(PARENT_IDLE)
    host_ran = tmp_path / "host.ran"
    parent = child(
        [sys.executable, str(parent_script), str(host_ran)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for_file(Path(f"{host_ran}.ready"))

        parent.send_signal(signal.SIGTERM)

        assert parent.wait(timeout=30) == 0
        assert host_ran.exists(), "the signal was swallowed: the host never shut down"
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=20)


def test_a_parent_without_the_owner_leaves_its_child_behind(
    tmp_path: Path, wait_for_file: Callable[..., None], child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """Without the lifecycle owner there is no bridge, and the docs say so.

    The adapter is not the process's owner any more, so a library user that
    never runs the owner gets the default disposition: the signal kills the
    parent and the child survives. That is the documented boundary (§1.2) —
    a story, not a silent gap — and this test is what keeps the document
    honest.
    """
    script = _script(tmp_path)
    parent_script = tmp_path / "parent_no_owner.py"
    parent_script.write_text(PARENT_NO_OWNER)
    pid_file = tmp_path / "child.pid"
    parent = child(
        [sys.executable, str(parent_script), str(script), str(pid_file)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for_file(pid_file)
        child_pid = int(pid_file.read_text())

        parent.send_signal(signal.SIGTERM)

        assert parent.wait(timeout=30) == -signal.SIGTERM
        # The boundary, stated: no owner, no bridge, and the child outlives
        # the parent. It is the caller's child to stop.
        assert _still_running(child_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=20)
        if pid_file.exists():
            _kill(int(pid_file.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
def test_a_sigterm_during_the_creation_stops_the_child_it_made(
    tmp_path: Path, wait_for_file: Callable[..., None], child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A signal that lands while the child is being created still stops it.

    The creation of the child is the one moment when the parent holds a
    process it cannot yet stop: the SIGTERM cancels the run, and the
    cancellation can be delivered while the child is still being created. The
    child must not be lost that way — it is created, stopped and reaped
    before the cancellation continues, and the parent still dies of the
    signal it was sent.

    The race is made deterministic: the creation is held open until the test
    lets it through, and the test waits for the cancellation to reach the
    creation before it does.
    """
    script = _script(tmp_path)
    parent_script = tmp_path / "parent_spawn_race.py"
    parent_script.write_text(PARENT_SPAWN_RACE)
    fake_pid_file = tmp_path / "fake.pid"
    child_pid_file = tmp_path / "child.pid"
    pending = tmp_path / "spawn.pending"
    release = tmp_path / "spawn.release"
    cancelled = tmp_path / "spawn.cancelled"
    parent = child(
        [
            sys.executable,
            str(parent_script),
            str(script),
            str(fake_pid_file),
            str(child_pid_file),
            str(pending),
            str(release),
            str(cancelled),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        # The creation is under way, and held open.
        wait_for_file(pending)
        parent.send_signal(signal.SIGTERM)
        # The cancellation reached the run while the creation was pending.
        wait_for_file(cancelled)
        # Now the child may be created — and it must be stopped.
        release.write_text("go")

        assert parent.wait(timeout=30) == -signal.SIGTERM
        assert child_pid_file.exists(), "the child was never created"
        assert not _still_running(int(child_pid_file.read_text()))
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=20)
        # A failed test must not leave a child behind either.
        for path in (child_pid_file, fake_pid_file):
            if path.exists():
                _kill(int(path.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
def test_two_concurrent_runs_share_the_signal_handler(
    tmp_path: Path, wait_for_file: Callable[..., None], child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A run that finishes early cannot take the bridge away from a sibling.

    The signal handler belongs to the process, not to a run: two runs in the
    same process share one registration. The short run here finishes first
    and gives the handler back — if the ownership were per run, the hanging
    run would lose its bridge, and the SIGTERM that follows would stop the
    parent without stopping the child it owns.
    """
    script = _script(tmp_path)
    parent_script = tmp_path / "parent_two.py"
    parent_script.write_text(PARENT_TWO)
    pid_file = tmp_path / "child.pid"
    marker = tmp_path / "short.done"
    parent = child(
        [sys.executable, str(parent_script), str(script), str(pid_file), str(marker)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        # The short run is over; the hanging one still owns a child.
        wait_for_file(marker)
        wait_for_file(pid_file)
        child_pid = int(pid_file.read_text())

        parent.send_signal(signal.SIGTERM)

        assert parent.wait(timeout=30) == -signal.SIGTERM
        assert not _still_running(child_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=20)
        # A failed test must not leave a child behind either.
        if pid_file.exists():
            _kill(int(pid_file.read_text()))


@pytest.mark.skipif(os.name == "nt", reason="Windows has no SIGTERM delivery to Python")
def test_a_sigterm_to_the_parent_stops_the_child_it_started(
    tmp_path: Path, wait_for_file: Callable[..., None], child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A parent that is told to stop does not leave the child running.

    The child sits in its own session, so the signal never reaches it:
    without the shutdown bridge, the child would keep driving the shared
    browser after the parent is gone. The parent still dies of the signal it
    was sent, so its exit status says why — even when the signal arrives
    twice, and even when the second one lands while the cleanup is running.
    """
    script = _script(tmp_path)
    parent_script = tmp_path / "parent.py"
    parent_script.write_text(PARENT)
    pid_file = tmp_path / "child.pid"
    parent = child(
        [sys.executable, str(parent_script), str(script), str(pid_file)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for_file(pid_file)
        child_pid = int(pid_file.read_text())

        parent.send_signal(signal.SIGTERM)
        parent.send_signal(signal.SIGTERM)

        assert parent.wait(timeout=30) == -signal.SIGTERM
        assert not _still_running(child_pid)
    finally:
        if parent.poll() is None:
            parent.kill()
        parent.wait(timeout=20)
        # A failed test must not leave a child behind either.
        if pid_file.exists():
            _kill(int(pid_file.read_text()))


def test_the_cleanup_can_run_twice(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """The cleanup is idempotent: a second pass finds nothing left to do.

    The cleanup runs on more than one path — a timeout, then the tail that
    checks the exit status — and it may run again when a cancellation lands
    during it. A second pass must not signal anything a second time, and it
    must not hang.
    """
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"

    async def scenario() -> None:
        proc = await process_adapter._spawn(
            (sys.executable, str(script), "hang", str(pid_file)), env=None, cwd=None
        )
        collect = asyncio.ensure_future(process_adapter._collect_output(proc))
        # The child publishes its pid when it starts: the wait is for the
        # file, not for a fixed slice of time — a slow start used to kill
        # the child before it could stamp itself.
        await _await_file(pid_file)

        first = await process_adapter._stop(proc, collect)
        second = await process_adapter._stop(proc, collect)

        # The first pass signalled the child; the second found it gone.
        assert first[1] is True
        assert second[1] is False
        assert proc.returncode is not None

    _run(scenario())

    assert not _still_running(int(pid_file.read_text()))
