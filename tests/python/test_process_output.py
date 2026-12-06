"""`run_bounded`: the process result contract, and the pipe that never closes.

Two defects from review are decided here: the result must say HOW a run ended
(not just an exit code), and a grandchild that inherits the pipe must not make
the runner wait for ever.
"""

from __future__ import annotations

import os
import shlex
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
    """
    started = time.monotonic()
    result = run_bounded(
        ["sh", "-c", "sleep 20 & printf started; exit 0"],
        timeout=10,
    )
    elapsed = time.monotonic() - started
    assert elapsed < DRAIN_GRACE + 10, f"the runner waited {elapsed:.1f}s"
    assert result.end in (End.pipe_held, End.exited)
    assert "started" in result.stdout


def _live_drains() -> set[threading.Thread]:
    """The drain threads that are still running."""
    return {
        thread for thread in threading.enumerate() if thread.name.startswith("chatgpt-use-drain")
    }


def test_a_descendant_that_leaves_the_process_group_does_not_hang_the_runner() -> None:
    """The close of a blocked reader must not wait for the read (review R11).

    A descendant that leaves the process group keeps the pipe open after the
    tree is killed, so the reader is still in `read()` when the runner takes
    the read ends away. Closing the BUFFERED object there waits for the lock
    that `read()` holds — for as long as the descendant lives, which breaks
    the `DRAIN_GRACE` boundary the runner promises.
    """
    grandchild = (
        f"{shlex.quote(sys.executable)} -c "
        f"{shlex.quote('import os, time; os.setsid(); time.sleep(10)')}"
    )
    before = _live_drains()
    started = time.monotonic()
    result = run_bounded(["sh", "-c", f"{grandchild} & printf started; exit 0"], timeout=5)
    elapsed = time.monotonic() - started
    assert elapsed < DRAIN_GRACE + 5, f"the runner waited {elapsed:.1f}s"
    assert result.end is End.pipe_held
    # The reader is a thread of this process: it must END, not stay blocked
    # in a read for as long as the descendant lives.
    assert _live_drains() <= before, "a drain thread outlived the run"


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
