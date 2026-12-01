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
import os
import signal
import subprocess
import sys
import time
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import pytest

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

#: A fake `chrome-use`. It does what the test tells it to, and nothing else.
FAKE_CHROME_USE = r'''
"""A fake chrome-use. It does what the test tells it to, and nothing else."""
import os
import signal
import sys
import time

mode = sys.argv[1]


def stamp():
    """Write our pid, so the test can look for us."""
    if len(sys.argv) > 2:
        with open(sys.argv[2], "w") as handle:
            handle.write(str(os.getpid()))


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
elif mode == "echo-arg":
    sys.stdout.write(sys.argv[2] + "\n")
'''


def _script(tmp_path: Path) -> Path:
    """The fake executable, on disk."""
    path = tmp_path / "fake_chrome_use.py"
    path.write_text(FAKE_CHROME_USE)
    return path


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


def _wait_for_file(path: Path, seconds: float = 20) -> None:
    """Wait for a marker file. The wait is bounded."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


def _still_running(pid: int) -> bool:
    """Is the process still there? POSIX only: the children we check are."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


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
def test_a_child_that_ignores_terminate_is_killed_and_reaped(tmp_path: Path) -> None:
    """A child that shrugs off the terminate gets the kill, and is reaped."""
    script = _script(tmp_path)
    pid_file = tmp_path / "child.pid"
    started = time.monotonic()
    with pytest.raises(ProcessTimeout) as caught:
        _run(run_process([sys.executable, str(script), "ignore-term", str(pid_file)], timeout=3.0))
    elapsed = time.monotonic() - started

    assert caught.value.returncode == -signal.SIGKILL
    assert elapsed < 3.0 + TERM_GRACE + REAP_WAIT + 1
    _wait_for_file(pid_file)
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
    if os.name != "nt":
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
    assert caught.value.submitted is Submitted.no
    if os.name != "nt":
        assert not _still_running(int(pid_file.read_text()))


def test_an_unrelated_browser_process_survives_a_timeout(tmp_path: Path) -> None:
    """The shared browser is not collateral damage of our own deadline."""
    script = _script(tmp_path)
    bystander = subprocess.Popen(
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
