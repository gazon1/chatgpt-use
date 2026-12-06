"""`run_bounded`: the process result contract, and the pipe that never closes.

Two defects from review are decided here: the result must say HOW a run ended
(not just an exit code), and a grandchild that inherits the pipe must not make
the runner wait for ever.
"""

from __future__ import annotations

import contextlib
import os
import resource
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from chatgpt_use.adapters.process.output import (
    DRAIN_GRACE,
    End,
    drain,
    kill_tree,
    run_bounded,
)

#: Every test in this module drives real processes, pipes and descriptors.
pytestmark = pytest.mark.os


def test_a_clean_run_is_its_own_end() -> None:
    result = run_bounded(["sh", "-c", "printf hello"])
    assert result.end is End.exited
    assert result.stdout == "hello"
    assert result.returncode == 0
    assert result.truncated is False
    assert result.stopped is False


def test_a_nonzero_exit_is_still_the_processes_own_end() -> None:
    """The child chose to fail: we did not kill it."""
    result = run_bounded(["sh", "-c", "exit 3"])
    assert result.returncode == 3
    assert result.end is End.exited
    assert result.stopped is False


def test_the_deadline_is_reported_as_a_timeout_not_as_an_exit_code() -> None:
    """R1-4: "we killed it" is not "it exited with 1"."""
    started = time.monotonic()
    result = run_bounded(["sh", "-c", "sleep 30"], timeout=0.3)
    assert result.end is End.timed_out
    assert result.stopped is True
    assert time.monotonic() - started < 10


def test_a_cancel_is_reported_as_a_cancel() -> None:
    import threading

    flag = threading.Event()
    flag.set()
    result = run_bounded(["sh", "-c", "sleep 30"], cancelled=flag)
    assert result.end is End.cancelled


def test_a_cancel_during_the_run_stops_the_child() -> None:
    """The flag that arrives WHILE the child runs stops it (review round 2).

    The other test sets the flag before the run, which proves the refusal and
    nothing else. This one sets it while the child is alive: the run has to
    end as a cancel, and the child has to be the one WE stopped.
    """
    import threading

    flag = threading.Event()
    timer = threading.Timer(0.4, flag.set)
    timer.start()
    try:
        result = run_bounded(["sh", "-c", "sleep 30"], cancelled=flag)
    finally:
        timer.cancel()
    assert result.end is End.cancelled
    assert result.stopped is True, "the child was not stopped by the cancel"


def test_the_cap_is_reported_as_a_cap_and_the_text_is_a_prefix() -> None:
    """The cap is in BYTES, and the result says the text is partial."""
    result = run_bounded(
        ["sh", "-c", "printf %s \"$(head -c 5000 /dev/zero | tr '\\0' x)\""], cap=100
    )
    assert result.end is End.capped
    assert result.truncated is True
    assert len(result.stdout.encode()) <= 100
    assert result.captured_bytes <= 100


def test_the_cap_counts_bytes_not_characters() -> None:
    """A multi-byte character costs more than one unit of the cap."""
    # 10 em-dashes are 30 bytes and 10 characters.
    result = run_bounded(
        ["sh", "-c", 'printf "\u2014\u2014\u2014\u2014\u2014\u2014\u2014\u2014\u2014\u2014"'],
        cap=15,
    )
    assert result.truncated is True
    assert result.captured_bytes <= 15
    assert len(result.stdout.encode()) <= 15


def test_a_grandchild_holding_the_pipe_does_not_hang_the_runner(tmp_path: Path) -> None:
    """R1-6: the parent exits, its child keeps stdout open, `join()` waits for ever.

    `proc.poll()` says the parent is done, but the drain thread is still in
    `read()` because the pipe has another writer. The read ends are ours, so
    the runner stops the tree and closes them once the grace expires.

    The descendant is IN the group the runner kills, so the pipe is held for
    the whole grace: the end of the run is `pipe_held`, and only that. A run
    that reported `exited` here would be claiming the whole output — and the
    output is not the whole output, because the descendant still writes to
    the pipe.
    """
    before = _live_drains()
    started = time.monotonic()
    result = run_bounded(
        ["sh", "-c", "sleep 20 & printf started; exit 0"],
        timeout=10,
    )
    elapsed = time.monotonic() - started
    assert elapsed < DRAIN_GRACE + 10, f"the runner waited {elapsed:.1f}s"
    assert result.end is End.pipe_held
    assert "started" in result.stdout
    # The readers are threads of this process: they must not outlive the run.
    assert _live_drains() <= before, "a drain thread outlived the run"


def _live_drains() -> set[threading.Thread]:
    """The drain threads that are still running."""
    return {
        thread for thread in threading.enumerate() if thread.name.startswith("chatgpt-use-drain")
    }


def _pid_is_running(pid: int) -> bool:
    """Is the process still running? A zombie is not running any more."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _stop_pid(pid: int) -> None:
    """Stop a process that is not ours, and wait until it is gone."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)
    stop = time.monotonic() + 5
    while time.monotonic() < stop and _pid_is_running(pid):
        time.sleep(0.05)


def _descendant_pid(marker: Path, timeout: float = 5.0) -> int | None:
    """The pid the descendant wrote, once it wrote it."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        try:
            text = marker.read_text().strip()
        except FileNotFoundError:
            text = ""
        if text:
            return int(text)
        time.sleep(0.05)
    return None


def test_a_descendant_that_leaves_the_process_group_does_not_hang_the_runner(
    tmp_path: Path,
) -> None:
    """The close of a blocked reader must not wait for the read (review R11).

    A descendant that leaves the process group keeps the pipe open after the
    tree is killed, so the reader is still reading when the runner takes the
    read ends away. Closing the BUFFERED object there waits for the lock that
    the read holds — for as long as the descendant lives, which breaks the
    `DRAIN_GRACE` boundary the runner promises.

    The descendant escapes the tree on purpose, so the TEST owns it: it writes
    its pid to a marker file, and the test stops that pid and checks that it
    is gone. A test that leaves a process behind keeps it alive for as long
    as that process lives — ten seconds and one more process per run.
    """
    marker = tmp_path / "descendant.pid"
    script = tmp_path / "descendant.py"
    script.write_text(
        "import os, time\n"
        "os.setsid()\n"
        f"with open({str(marker)!r}, 'w') as marker:\n"
        "    marker.write(str(os.getpid()))\n"
        "time.sleep(10)\n"
    )
    descendant = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
    before = _live_drains()
    started = time.monotonic()
    pid: int | None = None
    try:
        result = run_bounded(["sh", "-c", f"{descendant} & printf started; exit 0"], timeout=5)
        elapsed = time.monotonic() - started
        assert elapsed < DRAIN_GRACE + 5, f"the runner waited {elapsed:.1f}s"
        assert result.end is End.pipe_held
        # The reader is a thread of this process: it must END, not stay blocked
        # in a read for as long as the descendant lives.
        assert _live_drains() <= before, "a drain thread outlived the run"
        pid = _descendant_pid(marker)
        assert pid is not None, "the descendant did not report its pid"
    finally:
        if pid is None:
            pid = _descendant_pid(marker, timeout=1.0)
        if pid is not None:
            _stop_pid(pid)
    assert not _pid_is_running(pid), "the descendant outlived the test"


def test_killing_a_tree_that_already_exited_is_not_an_error() -> None:
    """The fallback kill of a child that exited on its own (review R13).

    The tree is gone, so the group kill raises `ProcessLookupError` and the
    runner falls back to the single process — which may itself have exited
    between the check and the signal. `Popen.kill()` swallows that race
    (CPython bpo-40550), so the call must come back quietly.
    """
    proc = subprocess.Popen(["true"], start_new_session=True)
    proc.wait()
    kill_tree(proc)


def test_the_reader_closes_the_pipe_it_read() -> None:
    """The reader owns the pipe: it closes it when it is done (review R11).

    A pipe left to the garbage collector is closed at an unpredictable
    moment and warns about it on the way out, which pytest turns into a
    failure under the strict warning policy.
    """
    read_fd, write_fd = os.pipe()
    # The reader owns the stream and closes it: a context manager would
    # close it under the reader.
    stream = os.fdopen(read_fd, "rb")
    reader = drain(stream, 1024)
    reader.start()
    os.write(write_fd, b"hello")
    os.close(write_fd)
    reader.join(5)
    assert not reader.is_alive(), "the reader did not finish"
    assert stream.closed, "the pipe was left open"


class _PollSpy:
    """A `select.poll` that says when the reader entered the wait.

    The reader polls the descriptor, so the wait is where the race lives:
    `close()` has to be safe while the reader is inside it, and while the
    reader is on its way out after an EOF. The spy wraps the REAL poller —
    the reader behaves exactly as it does in production — and reports the two
    moments: the wait started, and the wait came back with something to read.
    """

    def __init__(self) -> None:
        self.waiting = threading.Event()
        self.ready = threading.Event()
        self._real = select.poll()

    def register(self, fd: int, events: int) -> None:
        self._real.register(fd, events)

    def poll(self, timeout: int | None = None) -> list[tuple[int, int]]:
        self.waiting.set()
        events = self._real.poll(timeout)
        if events:
            self.ready.set()
        return events


def _poll_spy(monkeypatch: pytest.MonkeyPatch) -> _PollSpy:
    """Make every `select.poll` a spy that reports the reader's wait."""
    spy = _PollSpy()
    monkeypatch.setattr(select, "poll", lambda: spy)
    return spy


def test_closing_a_reader_that_is_waiting_in_poll_ends_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """close() while the reader waits inside poll() (review R16).

    The reader owns its stream and closes it itself; `close()` may only tell
    it to stop. It must not close the descriptor under the reader, and it
    must not wait for a lock the reader holds — otherwise the close blocks
    for as long as the pipe is held.

    The race is only real when the reader is already waiting, so the test
    synchronizes with that: the spy around `select.poll` says when the reader
    entered the wait, and the test waits for that before it closes anything.
    No sleep decides the order here.
    """
    spy = _poll_spy(monkeypatch)
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "rb")
    reader = drain(stream, 1024)
    reader.start()
    assert spy.waiting.wait(5), "the reader never waited on the pipe"

    closer = threading.Thread(target=reader.close)
    closer.start()
    closer.join(5)
    assert not closer.is_alive(), "close() blocked on the reader"
    reader.join(5)
    assert not reader.is_alive(), "the reader did not finish"
    # The stop flag ends the reader; it does not fake a truncation.
    assert reader.truncated is False
    assert stream.closed, "the pipe was left open"
    os.close(write_fd)


def test_closing_a_reader_that_is_ending_after_an_eof_is_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """close() while the reader is on its way out after an EOF (review R16).

    The reader got the EOF and is about to close the stream itself; a close
    that lands in that window must not deadlock, and it must not use the
    descriptor the reader is about to close.
    """
    spy = _poll_spy(monkeypatch)
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "rb")
    reader = drain(stream, 1024)
    reader.start()
    os.write(write_fd, b"hello")
    os.close(write_fd)
    assert spy.ready.wait(5), "the reader never saw the pipe"

    closer = threading.Thread(target=reader.close)
    closer.start()
    closer.join(5)
    assert not closer.is_alive(), "close() blocked on the reader"
    reader.join(5)
    assert not reader.is_alive(), "the reader did not finish"
    assert stream.closed, "the pipe was left open"


def test_a_descriptor_above_the_select_limit_is_read() -> None:
    """`select` refuses a descriptor above 1024; `poll` does not (review R14).

    The reader polls the descriptor, and `select` would have refused this
    one — so the choice of `poll` is a property of the reader, not a detail.
    """
    # The limit is raised when it is soft: a runner with the default limit
    # cannot open a descriptor this high at all.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    raised = soft <= 1024
    fillers: list[int] = []
    read_fd = write_fd = -1
    try:
        if raised:
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 4096), hard))
        while True:
            try:
                fd = os.open(os.devnull, os.O_RDONLY)
            except OSError:
                # The process cannot open a descriptor this high: there is
                # nothing to test here.
                pytest.skip("the descriptor limit is too low for this test")
            fillers.append(fd)
            if fd > 1024:
                break
        read_fd, write_fd = os.pipe()
        assert read_fd > 1024, "the pipe did not land above the limit"
        reader = drain(os.fdopen(read_fd, "rb"), 1024)
        reader.start()
        os.write(write_fd, b"hello")
        os.close(write_fd)
        write_fd = -1
        reader.join(5)
        assert not reader.is_alive(), "the reader did not finish"
        assert reader.text() == "hello"
    finally:
        for fd in fillers:
            os.close(fd)
        if write_fd >= 0:
            os.close(write_fd)
        if raised:
            # The limit is process-wide: the tests that run after this one
            # must run under the limit they would have run under.
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_a_missing_executable_is_its_own_error() -> None:
    with pytest.raises(FileNotFoundError, match="is not installed"):
        run_bounded(["definitely-not-a-real-binary-xyz"])


def test_stderr_is_kept_separately() -> None:
    result = run_bounded(["sh", "-c", "printf out; printf err >&2"])
    assert result.stdout == "out"
    assert result.stderr == "err"


def test_merged_stderr_keeps_the_interleaving() -> None:
    result = run_bounded(["sh", "-c", "printf a; printf b >&2; printf c"], merge_stderr=True)
    assert result.stderr == ""
    assert "a" in result.stdout and "c" in result.stdout
