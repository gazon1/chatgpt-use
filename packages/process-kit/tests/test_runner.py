"""The contract suite: real child processes, real deadlines, real pipes.

Every case here runs a REAL subprocess, inside a real Trio runtime. The
library's promises are about what happens to a process - a deadline that
stops it, a tree that dies with it, a pipe a descendant holds open - and a
mock proves none of them.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest
import trio

import process_kit.backend
import process_kit.runner
from process_kit.command import CommandSpec
from process_kit.result import (
    Cancelled,
    Capped,
    Exited,
    IncompleteCapture,
    SpawnFailed,
    SpawnFailureKind,
    TimedOut,
)
from process_kit.runner import run, stop_left_running
from process_kit.supervision import DirectChild, OwnedProcessTree, ProcessPolicy, StreamMode

pytestmark = [pytest.mark.os, pytest.mark.trio]

PYTHON = sys.executable

#: A child that writes to both streams and exits.
BOTH = "import sys; sys.stdout.write('out'); sys.stdout.flush(); sys.stderr.write('err')"

#: A child that starts a descendant and exits, leaving the pipe open.
HOLDER = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush()"
)

#: A child that starts a descendant that LEAVES the group, and waits.
LEAVES_AND_WAITS = (
    "import subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', "
    "'import os, time; os.setsid(); time.sleep(30)']); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush(); time.sleep(30)"
)

#: A child that starts a descendant that holds ONE pipe and exits.
HOLDER_OF_ONE = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
    "stderr=subprocess.DEVNULL); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush()"
)


def tree_policy(
    *,
    timeout: float | None = None,
    stdout_cap: int | None = None,
    stderr_cap: int | None = None,
    streams: StreamMode = StreamMode.CAPTURED,
    drain_grace: float = 0.5,
    terminate_grace: float = 0.5,
) -> ProcessPolicy:
    """The policy a consumer of the owned tree uses."""
    return ProcessPolicy(
        strategy=OwnedProcessTree(drain_grace=drain_grace, terminate_grace=terminate_grace),
        timeout=timeout,
        streams=streams,
        stdout_cap=stdout_cap,
        stderr_cap=stderr_cap,
    )


def python(code: str, *args: str, **kwargs: object) -> CommandSpec:
    """A command that runs `code` in this interpreter."""
    return CommandSpec(PYTHON, ("-c", code, *args), **kwargs)  # ty: ignore[invalid-argument-type]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_gone(pid: int, timeout: float = 5.0) -> bool:
    """Wait for a pid to leave the process table."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def open_fds() -> int:
    """How many descriptors this process has open."""
    return len(os.listdir("/proc/self/fd"))


def boundaries() -> set[str]:
    """The ownership boundaries that are on disk right now."""
    root = process_kit.backend.cgroup_support().root
    if root is None:
        return set()
    return {path.name for path in root.glob("process-kit-*")}


async def test_the_argv_boundaries_survive_verbatim() -> None:
    result = await run(
        python("import sys; sys.stdout.write(sys.argv[1])", "a b"),
        tree_policy(timeout=10.0),
    )
    assert result.stdout == b"a b"


async def test_the_child_runs_in_the_working_directory_it_was_given(tmp_path: Path) -> None:
    result = await run(
        python("import os, sys; sys.stdout.write(os.getcwd())", cwd=tmp_path),
        tree_policy(timeout=10.0),
    )
    assert result.stdout.decode() == str(tmp_path)


async def test_an_inherited_environment_is_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROCESS_KIT_PROBE", "here")
    result = await run(
        python("import os, sys; sys.stdout.write(os.environ.get('PROCESS_KIT_PROBE', ''))"),
        tree_policy(timeout=10.0),
    )
    assert result.stdout == b"here"


async def test_an_empty_environment_is_empty_and_not_the_inherited_one() -> None:
    result = await run(
        python("import os, sys; sys.stdout.write(os.environ.get('PATH', 'none'))", env={}),
        tree_policy(timeout=10.0),
    )
    assert result.stdout == b"none"


async def test_the_payload_reaches_the_child_on_stdin() -> None:
    result = await run(
        python("import sys; sys.stdout.write(sys.stdin.read())"),
        tree_policy(timeout=10.0),
        stdin=b"payload",
    )
    assert result.stdout == b"payload"


async def test_a_passed_descriptor_is_open_in_the_child(tmp_path: Path) -> None:
    path = tmp_path / "passed"
    path.write_text("x")
    fd = os.open(path, os.O_RDONLY)
    try:
        result = await run(
            python(
                "import os, sys; sys.stdout.buffer.write(os.read(int(sys.argv[1]), 1))",
                str(fd),
                pass_fds=(fd,),
            ),
            tree_policy(timeout=10.0),
        )
    finally:
        os.close(fd)
    assert result.stdout == b"x"


async def test_an_inherited_stream_is_not_captured() -> None:
    result = await run(
        python("import sys; sys.stdout.write('live')"),
        tree_policy(timeout=10.0, streams=StreamMode.INHERITED),
    )
    assert result.stdout == b""
    assert result.complete


async def test_a_merged_stream_is_one_interleaved_log() -> None:
    result = await run(
        python(BOTH),
        tree_policy(timeout=10.0, streams=StreamMode.MERGED),
    )
    assert result.stdout == b"outerr"
    assert result.stderr == b""


async def test_the_two_streams_stay_apart_when_they_are_captured() -> None:
    result = await run(python(BOTH), tree_policy(timeout=10.0))
    assert result.stdout == b"out"
    assert result.stderr == b"err"


async def test_both_streams_under_pressure_come_back_whole() -> None:
    code = (
        "import sys; "
        "sys.stdout.write('o' * 200000); sys.stdout.flush(); "
        "sys.stderr.write('e' * 200000); sys.stderr.flush()"
    )
    result = await run(python(code), tree_policy(timeout=20.0))
    assert result.stdout == b"o" * 200000
    assert result.stderr == b"e" * 200000
    assert result.complete


async def test_the_cap_stops_the_run_and_keeps_what_fits() -> None:
    result = await run(
        python("import sys, time; sys.stdout.write('x' * 100000); time.sleep(30)"),
        tree_policy(timeout=20.0, stdout_cap=1000),
    )
    assert isinstance(result.outcome, Capped)
    assert result.stdout == b"x" * 1000
    assert result.truncated


async def test_an_uncapped_capture_keeps_everything() -> None:
    result = await run(
        python("import sys; sys.stdout.write('x' * 100000)"), tree_policy(timeout=20.0)
    )
    assert len(result.stdout) == 100000


async def test_a_non_zero_exit_is_reported_as_the_exit_it_is() -> None:
    result = await run(python("raise SystemExit(3)"), tree_policy(timeout=10.0))
    assert isinstance(result.outcome, Exited)
    assert result.returncode == 3
    assert result.complete


async def test_empty_output_is_empty_and_complete() -> None:
    result = await run(python("pass"), tree_policy(timeout=10.0))
    assert result.stdout == b""
    assert result.complete


async def test_the_output_is_bytes_and_never_text() -> None:
    result = await run(
        python("import sys; sys.stdout.buffer.write(bytes([255]))"), tree_policy(timeout=10.0)
    )
    assert result.stdout == bytes([255])


async def test_the_deadline_stops_the_child_and_ends_the_waiting() -> None:
    began = time.monotonic()
    result = await run(
        python("import time; time.sleep(30)"), tree_policy(timeout=0.5, drain_grace=0.2)
    )
    elapsed = time.monotonic() - began
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is None
    assert result.stopped
    assert elapsed < 5.0


async def test_the_cancel_flag_stops_the_child() -> None:
    flag = threading.Event()
    timer = threading.Timer(0.3, flag.set)
    timer.start()
    try:
        result = await run(
            python("import time; time.sleep(30)"),
            tree_policy(timeout=20.0, drain_grace=0.2),
            cancelled=flag,
        )
    finally:
        timer.cancel()
    assert isinstance(result.outcome, Cancelled)
    assert result.left_running is None


async def test_a_trio_event_is_the_native_cancel_flag() -> None:
    flag = trio.Event()

    async def cancel() -> None:
        await trio.sleep(0.3)
        flag.set()

    async with trio.open_nursery() as nursery:
        nursery.start_soon(cancel)
        result = await run(
            python("import time; time.sleep(30)"),
            tree_policy(timeout=20.0, drain_grace=0.2),
            cancelled=flag,
        )
    assert isinstance(result.outcome, Cancelled)


async def test_a_cancel_flag_that_is_already_set_stops_the_run() -> None:
    flag = threading.Event()
    flag.set()
    result = await run(
        python("import time; time.sleep(30)"),
        tree_policy(timeout=20.0, drain_grace=0.2),
        cancelled=flag,
    )
    assert isinstance(result.outcome, Cancelled)


async def test_a_descendant_that_holds_the_pipe_leaves_the_capture_incomplete() -> None:
    result = await run(python(HOLDER), tree_policy(timeout=20.0, drain_grace=0.3))
    assert isinstance(result.outcome, IncompleteCapture)
    assert result.partial
    assert not result.truncated
    # The descendant is gone all the same: the tree strategy owns it.
    pid = int(result.stdout)
    assert wait_gone(pid)


async def test_a_missing_executable_is_not_a_non_zero_exit() -> None:
    result = await run(CommandSpec("definitely-not-a-command-here"), tree_policy(timeout=10.0))
    assert isinstance(result.outcome, SpawnFailed)
    assert result.outcome.kind is SpawnFailureKind.MISSING_EXECUTABLE


async def test_a_command_that_cannot_be_executed_is_not_a_missing_one(tmp_path: Path) -> None:
    path = tmp_path / "not-executable"
    path.write_text("x")
    path.chmod(0o644)
    result = await run(CommandSpec(str(path)), tree_policy(timeout=10.0))
    assert isinstance(result.outcome, SpawnFailed)
    assert result.outcome.kind is SpawnFailureKind.PERMISSION_DENIED


async def test_a_missing_working_directory_is_not_a_missing_command(tmp_path: Path) -> None:
    result = await run(python("pass", cwd=tmp_path / "nowhere"), tree_policy(timeout=10.0))
    assert isinstance(result.outcome, SpawnFailed)
    assert result.outcome.kind is not SpawnFailureKind.MISSING_EXECUTABLE


async def test_the_owned_tree_takes_the_descendants_with_it() -> None:
    result = await run(python(HOLDER), tree_policy(timeout=20.0, drain_grace=0.3))
    pid = int(result.stdout)
    assert wait_gone(pid)


async def test_the_direct_child_strategy_leaves_the_descendant_alone() -> None:
    policy = ProcessPolicy(strategy=DirectChild(), timeout=5.0, streams=StreamMode.CAPTURED)
    result = await run(python(HOLDER), policy)
    pid = int(result.stdout)
    try:
        # The descendant is NOT ours: the direct-child strategy promises
        # nothing about it, and it is still there.
        assert alive(pid)
    finally:
        os.kill(pid, 9)
        assert wait_gone(pid)


async def test_the_readers_are_all_gone_when_the_run_returns() -> None:
    before = open_fds()
    for _ in range(5):
        await run(python(BOTH), tree_policy(timeout=10.0))
    assert open_fds() <= before + 1


async def test_a_descendant_that_holds_the_stdin_pipe_does_not_hang_the_run() -> None:
    code = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'], "
        "stdin=subprocess.PIPE); "
        "time.sleep(0.2); sys.exit(0)"
    )
    began = time.monotonic()
    result = await run(python(code), tree_policy(timeout=10.0), stdin=b"payload")
    assert time.monotonic() - began < 8.0
    # The descendant holds the pipe open, so the capture is a prefix: the
    # run does not hang, and it says what it got.
    assert isinstance(result.outcome, IncompleteCapture)


async def test_a_child_that_exits_without_reading_the_payload_does_not_hang_the_run() -> None:
    result = await run(
        python("import sys; sys.exit(0)"), tree_policy(timeout=10.0), stdin=b"x" * 100000
    )
    assert isinstance(result.outcome, Exited)


async def test_the_cap_keeps_exactly_the_cap() -> None:
    result = await run(
        python("import sys; sys.stdout.write('x' * 5000)"),
        tree_policy(timeout=10.0, stdout_cap=100),
    )
    assert result.stdout == b"x" * 100
    assert isinstance(result.outcome, Capped)


async def test_a_zero_cap_is_a_cap() -> None:
    result = await run(
        python("import sys; sys.stdout.write('x' * 10)"),
        tree_policy(timeout=10.0, stdout_cap=0),
    )
    assert result.stdout == b""
    assert isinstance(result.outcome, Capped)


async def test_a_cap_that_lands_on_the_chunk_boundary_is_not_a_cap() -> None:
    result = await run(
        python("import sys; sys.stdout.write('x' * 10)"),
        tree_policy(timeout=10.0, stdout_cap=10),
    )
    assert isinstance(result.outcome, Exited)
    assert result.complete


async def test_a_cap_the_child_reached_on_its_own_stopped_nothing() -> None:
    """The child finished first, so the cap stopped nothing.

    The order is the child's doing and not the scheduler's: it exits at
    once, and a DESCENDANT writes the bytes a moment later - so the runner
    sees the exit first and the cap during the drain.
    """
    code = (
        "import subprocess, sys; "
        'subprocess.Popen([sys.executable, "-c", '
        '"import sys, time; time.sleep(0.2); sys.stdout.buffer.write(bytes(100000))"]); '
        "sys.exit(0)"
    )
    result = await run(python(code), tree_policy(timeout=10.0, stdout_cap=1024))
    assert isinstance(result.outcome, Capped)
    assert result.returncode == 0
    assert result.stopped is False


@pytest.mark.filterwarnings("ignore::ResourceWarning")
async def test_the_direct_child_strategy_does_not_wait_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline ends the WAITING, and nothing after it may add a second.

    A child this user may not be able to signal refuses the signal. The
    answer still comes back when the deadline arrives, and the child is
    handed back instead of being lost: the caller owns it and can stop it.
    """

    def refuse(process: trio.Process) -> None:
        return None

    monkeypatch.setattr(process_kit.backend, "stop_direct_child", refuse)
    policy = ProcessPolicy(strategy=DirectChild(), timeout=0.5, streams=StreamMode.CAPTURED)
    began = time.monotonic()
    result = await run(python("import time; time.sleep(30)"), policy)
    elapsed = time.monotonic() - began
    assert isinstance(result.outcome, TimedOut)
    # Half a second of deadline, and no second of waiting after it.
    assert elapsed < 1.5
    assert result.left_running is not None
    assert alive(result.left_running.pid)
    assert result.stopped is False
    # And the caller can end it, through the public API.
    monkeypatch.undo()
    assert await stop_left_running(result.left_running) is True
    assert wait_gone(result.left_running.pid)


async def test_a_child_that_took_the_signal_is_not_handed_back() -> None:
    result = await run(
        python("import time; time.sleep(30)"), tree_policy(timeout=0.5, drain_grace=0.2)
    )
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is None
    assert result.stopped is True


async def test_an_exception_in_the_supervisor_leaves_no_child_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the supervisor broke")

    monkeypatch.setattr(process_kit.runner, "_watch_exit", explode)
    with pytest.raises(RuntimeError):
        await run(python("import time; time.sleep(30)"), tree_policy(timeout=10.0))
    # The child was started, and the run still owns it: the tree is settled
    # on the way out, and the boundary is gone.
    assert boundaries() == set()


async def test_several_failures_are_reported_as_the_group_they_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two readers that fail are two failures, and the caller sees both.

    A group of one is unwrapped - the caller asked for the error that broke
    the run - and a group of several is passed on as it is.
    """

    async def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the supervisor broke")

    monkeypatch.setattr(process_kit.runner, "_read", explode)
    with pytest.raises(BaseExceptionGroup) as caught:
        await run(python("import time; time.sleep(30)"), tree_policy(timeout=10.0))
    assert all(isinstance(error, RuntimeError) for error in caught.value.exceptions)
    assert boundaries() == set()


async def test_a_run_after_a_broken_one_still_answers() -> None:
    result = await run(python("import sys; sys.stdout.write('ok')"), tree_policy(timeout=10.0))
    assert result.stdout == b"ok"


async def test_the_deadline_beats_an_exit_the_runner_noticed_too_late() -> None:
    result = await run(
        python("import time; time.sleep(0.2)"), tree_policy(timeout=0.05, drain_grace=0.1)
    )
    assert isinstance(result.outcome, TimedOut)
    assert result.returncode is None


async def test_an_exit_inside_the_budget_is_the_exit_the_runner_saw() -> None:
    result = await run(python("raise SystemExit(7)"), tree_policy(timeout=10.0))
    assert isinstance(result.outcome, Exited)
    assert result.returncode == 7


async def test_the_cancel_flag_wins_over_the_deadline() -> None:
    flag = threading.Event()
    flag.set()
    result = await run(
        python("import time; time.sleep(30)"),
        tree_policy(timeout=10.0, drain_grace=0.2),
        cancelled=flag,
    )
    assert isinstance(result.outcome, Cancelled)


async def test_a_deadline_during_a_large_stdin_transfer_ends_the_run() -> None:
    result = await run(
        python("import sys, time; sys.stdin.read(); time.sleep(30)"),
        tree_policy(timeout=0.5, drain_grace=0.2),
        stdin=b"x" * 10000000,
    )
    assert isinstance(result.outcome, TimedOut)


async def test_a_child_that_keeps_writing_does_not_outlive_the_deadline() -> None:
    result = await run(
        python("import sys, time\nwhile True: sys.stdout.write('x' * 1000)"),
        tree_policy(timeout=0.5, drain_grace=0.2),
    )
    assert isinstance(result.outcome, TimedOut)


async def test_the_ownership_boundary_is_removed_after_the_run() -> None:
    before = boundaries()
    await run(python(BOTH), tree_policy(timeout=10.0))
    assert boundaries() == before


async def test_the_tree_strategy_refuses_to_run_without_a_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse() -> None:
        raise process_kit.backend.OwnershipUnavailable("no cgroup here")

    monkeypatch.setattr(process_kit.backend, "create_boundary", refuse)
    result = await run(python(BOTH), tree_policy(timeout=10.0))
    assert isinstance(result.outcome, SpawnFailed)
    assert "no cgroup here" in result.outcome.message


async def test_a_cancelled_run_still_settles_the_tree() -> None:
    """An outside cancellation ends the run AND stops what it owns."""
    with trio.move_on_after(0.5) as scope:
        scope.cancel()
        await run(python("import time; time.sleep(30)"), tree_policy(timeout=30.0))
    assert scope.cancelled_caught
    assert boundaries() == set()
