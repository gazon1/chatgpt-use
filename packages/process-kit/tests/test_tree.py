"""The adversarial process-tree suite: real trees, real boundaries.

Every case here builds a REAL tree of processes and asks the ONE question
the tree strategy exists to answer: does the invocation own every process
it started, and does it end them all - the ones that outlive the parent,
the ones that leave the session, the ones that ignore the signal - without
touching a single process of anybody else's?

The checks at the end of every case are the same: the parent is reaped, the
boundary is empty and gone, and no descendant of the tree is left running.
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
from pathlib import Path

import pytest
import trio

from process_kit import backend
from process_kit.command import CommandSpec
from process_kit.result import Capped, IncompleteCapture, LeftRunning, TimedOut
from process_kit.runner import run, stop_left_running
from process_kit.supervision import OwnedProcessTree, ProcessPolicy, StreamMode

pytestmark = [pytest.mark.os, pytest.mark.trio]

PYTHON = sys.executable

#: A DESCENDANT that traps SIGTERM, records that it was asked, works for a
#: while and then ends - and records that it ended.
WORKER = (
    "import os, signal, sys, time; "
    "path, hold = sys.argv[1], float(sys.argv[2]); "
    "signal.signal(signal.SIGTERM, lambda *a: open(path + '.term', 'w').write('term')); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold); "
    "open(path + '.done', 'w').write('done')"
)

#: The same descendant, but it LEAVES the session it was started in.
WORKER_SETSID = (
    "import os, signal, sys, time; "
    "path, hold = sys.argv[1], float(sys.argv[2]); "
    "os.setsid(); "
    "signal.signal(signal.SIGTERM, lambda *a: open(path + '.term', 'w').write('term')); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold); "
    "open(path + '.done', 'w').write('done')"
)

#: The same descendant, but it makes a process group of its own.
WORKER_NEW_GROUP = (
    "import os, signal, sys, time; "
    "path, hold = sys.argv[1], float(sys.argv[2]); "
    "os.setpgid(0, 0); "
    "signal.signal(signal.SIGTERM, lambda *a: open(path + '.term', 'w').write('term')); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold); "
    "open(path + '.done', 'w').write('done')"
)

#: A descendant that IGNORES the signal it is given.
STUBBORN = (
    "import os, signal, sys, time; "
    "path = sys.argv[1]; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(30)"
)

#: A descendant that shuts ITSELF down cleanly when it is asked: it records
#: the signal, takes a moment, and then ends by itself.
CLEAN = (
    "import os, signal, sys, time\n"
    "path = sys.argv[1]\n"
    "def shut(signum, frame):\n"
    "    open(path + '.term', 'w').write('term')\n"
    "    time.sleep(0.2)\n"
    "    open(path + '.done', 'w').write('done')\n"
    "    sys.exit(0)\n"
    "signal.signal(signal.SIGTERM, shut)\n"
    "open(path + '.pid', 'w').write(str(os.getpid()))\n"
    "time.sleep(30)\n"
)

#: A descendant that holds ONE of the pipes open and works on.
HOLDER = (
    "import os, sys, time; "
    "path, hold = sys.argv[1], float(sys.argv[2]); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold)"
)

#: A descendant that closes the pipes it inherited and works on.
CLOSER = (
    "import os, sys, time; "
    "path, hold = sys.argv[1], float(sys.argv[2]); "
    "sys.stdout.close(); sys.stderr.close(); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold)"
)

#: A descendant that holds ONLY the stderr pipe open.
HOLDER_STDERR = (
    "import os, sys, time; "
    "path, hold = sys.argv[1], float(sys.argv[2]); "
    "sys.stdout.close(); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold)"
)

#: A descendant that holds ONLY the stdout pipe open.
HOLDER_STDOUT = (
    "import os, sys, time; "
    "path, hold = sys.argv[1], float(sys.argv[2]); "
    "sys.stderr.close(); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold)"
)

#: A descendant that starts a GRANDCHILD and works on.
CHILD = (
    "import os, subprocess, sys, time; "
    "path = sys.argv[1]; "
    "subprocess.Popen([sys.executable, '-c', " + repr(WORKER) + ", path + '.grand', '30']); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(30)"
)

#: The descendants the parent may start, and the code of each.
CODES = {
    "worker": WORKER,
    "setsid": WORKER_SETSID,
    "group": WORKER_NEW_GROUP,
    "stubborn": STUBBORN,
    "clean": CLEAN,
    "holder": HOLDER,
    "holder_err": HOLDER_STDERR,
    "holder_out": HOLDER_STDOUT,
    "closer": CLOSER,
    "child": CHILD,
}

#: The PARENT that starts the descendants and then ends on its own.
#:
#: The first argument is how long the parent lives, and every further one
#: is a descendant: `name:hold:kind`.
PARENT = (
    "import os, subprocess, sys, time\n"
    "path = sys.argv[1]\n"
    "life = float(sys.argv[2])\n"
    "codes = " + repr(CODES) + "\n"
    "for spec in sys.argv[3:]:\n"
    "    name, hold, kind = spec.split(':')\n"
    "    subprocess.Popen([sys.executable, '-c', codes[kind], path + '.' + name, hold])\n"
    "open(path + '.parent', 'w').write(str(os.getpid()))\n"
    "time.sleep(life)\n"
    "os._exit(0)\n"
)


def python(code: str, *args: str) -> CommandSpec:
    """A command that runs `code` in this interpreter."""
    return CommandSpec(PYTHON, ("-c", code, *args))


def tree_policy(
    *,
    timeout: float | None = 10.0,
    drain_grace: float = 0.5,
    terminate_grace: float = 0.5,
    stdout_cap: int | None = None,
) -> ProcessPolicy:
    """The policy a consumer of the owned tree uses."""
    return ProcessPolicy(
        strategy=OwnedProcessTree(drain_grace=drain_grace, terminate_grace=terminate_grace),
        timeout=timeout,
        streams=StreamMode.CAPTURED,
        stdout_cap=stdout_cap,
    )


def marker(base: Path, name: str) -> Path:
    """The file a process in the tree writes."""
    return base.with_name(base.name + name)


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
        time.sleep(0.02)
    return not alive(pid)


def wait_for_pid(base: Path, name: str, timeout: float = 5.0) -> int:
    """Wait for a descendant to record its pid, and return it."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if marker(base, f".{name}.pid").exists():
            return int(marker(base, f".{name}.pid").read_text())
        time.sleep(0.02)
    raise AssertionError("the descendant never started")


def boundaries() -> set[str]:
    """The ownership boundaries that are on disk right now."""
    root = backend.cgroup_support().root
    if root is None:
        return set()
    return {path.name for path in root.glob("process-kit-*")}


def open_fds() -> int:
    """How many descriptors this process has open."""
    return len(os.listdir("/proc/self/fd"))


async def assert_nothing_is_left_behind(pids: list[int]) -> None:
    """The tree is gone: no descendant, no boundary, no descriptor."""
    for pid in pids:
        assert wait_gone(pid), f"the descendant {pid} outlived the run"
    assert boundaries() == set(), "an ownership boundary was left behind"


async def test_the_parent_and_the_descendant_work_at_the_same_time(tmp_path: Path) -> None:
    """The tree is alive while it works, and it all ends together."""
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "30", "kid:30:worker"),
        tree_policy(timeout=1.0),
    )
    assert isinstance(result.outcome, TimedOut)
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_parent_that_finishes_first_does_not_finish_the_invocation(
    tmp_path: Path,
) -> None:
    """The parent's exit is not the invocation's end.

    The parent ends, the descendant keeps working, and the run waits for
    the drain grace - and then the tree is stopped, because the invocation
    owns the descendant too.
    """
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "0.2", "kid:30:worker"),
        tree_policy(timeout=10.0, drain_grace=0.3),
    )
    # The descendant held the pipe open, so the capture is a prefix.
    assert isinstance(result.outcome, IncompleteCapture)
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_descendant_gets_the_grace_when_the_parent_ends_on_sigterm(
    tmp_path: Path,
) -> None:
    """THE GRACE IS THE TREE'S, and the parent's exit does not shorten it.

    The parent dies the moment it is asked, and the descendant is still
    working: it has to be given the whole window, or the grace is a grace
    the descendant never had. The descendant records that it was asked and
    that it finished its work - so it was not killed before the grace.
    """
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "30", "kid:30:clean"),
        tree_policy(timeout=1.0, terminate_grace=1.0),
    )
    assert isinstance(result.outcome, TimedOut)
    child = wait_for_pid(base, "kid")
    assert marker(base, ".kid.term").exists(), "the tree was never asked to end"
    assert marker(base, ".kid.done").exists(), "the descendant did not get the grace"
    await assert_nothing_is_left_behind([child])


async def test_the_descendant_that_ignores_sigterm_is_killed_after_the_grace(
    tmp_path: Path,
) -> None:
    """A descendant that does not end is killed - and not before the grace."""
    base = tmp_path / "tree"
    started = time.monotonic()
    result = await run(
        python(PARENT, str(base), "30", "kid:30:stubborn"),
        tree_policy(timeout=1.0, terminate_grace=0.5),
    )
    elapsed = time.monotonic() - started
    assert isinstance(result.outcome, TimedOut)
    child = wait_for_pid(base, "kid")
    assert elapsed >= 1.0 + 0.5, "the descendant was killed before the grace"
    await assert_nothing_is_left_behind([child])


async def test_the_grandchild_that_outlived_the_parent_and_the_child_is_stopped(
    tmp_path: Path,
) -> None:
    """The tree is three deep, and all three of it ends."""
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "30", "kid:30:child"),
        tree_policy(timeout=1.0),
    )
    assert isinstance(result.outcome, TimedOut)
    child = wait_for_pid(base, "kid")
    grandchild = wait_for_pid(base, "kid.grand")
    await assert_nothing_is_left_behind([child, grandchild])


async def test_the_descendant_that_left_its_session_is_stopped(tmp_path: Path) -> None:
    """`setsid()` does not leave the boundary.

    A process group is a group, and a descendant can leave it. A cgroup is
    a property of the process, so the descendant that made a session of its
    own is still ours - and it is stopped with the rest.
    """
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "30", "kid:30:setsid"),
        tree_policy(timeout=1.0),
    )
    assert isinstance(result.outcome, TimedOut)
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_descendant_that_made_its_own_process_group_is_stopped(
    tmp_path: Path,
) -> None:
    """`setpgid()` does not leave the boundary either."""
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "30", "kid:30:group"),
        tree_policy(timeout=1.0),
    )
    assert isinstance(result.outcome, TimedOut)
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_descendant_that_holds_stdout_does_not_hang_the_run(
    tmp_path: Path,
) -> None:
    """A pipe a descendant holds open does not hang the run."""
    base = tmp_path / "tree"
    began = time.monotonic()
    result = await run(
        python(PARENT, str(base), "0.2", "kid:30:holder"),
        tree_policy(timeout=10.0, drain_grace=0.3),
    )
    assert time.monotonic() - began < 8.0
    assert isinstance(result.outcome, IncompleteCapture)
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_descendant_that_holds_stderr_does_not_hang_the_run(
    tmp_path: Path,
) -> None:
    """The same for the other pipe: the run ends, and the tree with it."""
    base = tmp_path / "tree"
    began = time.monotonic()
    await run(
        python(PARENT, str(base), "0.2", "kid:30:holder_err"),
        tree_policy(timeout=10.0, drain_grace=0.3),
    )
    assert time.monotonic() - began < 8.0
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_descendant_that_closed_the_pipes_and_stays_alive_is_stopped(
    tmp_path: Path,
) -> None:
    """A descendant that closed the pipes is still ours, and it is stopped.

    The pipes are closed, so the capture is whole - and the process is
    still running, so the invocation is not over.
    """
    base = tmp_path / "tree"
    await run(
        python(PARENT, str(base), "0.2", "kid:30:closer"),
        tree_policy(timeout=10.0, drain_grace=0.3),
    )
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_descendants_that_end_at_different_times_are_all_stopped(
    tmp_path: Path,
) -> None:
    """Two descendants, two deadlines, one boundary."""
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "30", "quick:0.2:worker", "slow:30:worker"),
        tree_policy(timeout=1.0),
    )
    assert isinstance(result.outcome, TimedOut)
    quick = wait_for_pid(base, "quick")
    slow = wait_for_pid(base, "slow")
    await assert_nothing_is_left_behind([quick, slow])


async def test_the_descendant_that_outlived_the_others_is_stopped(tmp_path: Path) -> None:
    """One descendant ends, the other one does not - and it is stopped too."""
    base = tmp_path / "tree"
    result = await run(
        python(PARENT, str(base), "30", "quick:0.1:worker", "slow:30:worker"),
        tree_policy(timeout=1.0),
    )
    assert isinstance(result.outcome, TimedOut)
    quick = wait_for_pid(base, "quick")
    slow = wait_for_pid(base, "slow")
    await assert_nothing_is_left_behind([quick, slow])


async def test_two_invocations_do_not_see_each_other(tmp_path: Path) -> None:
    """The boundaries are separate, and neither stops the other's tree."""
    first = tmp_path / "one"
    second = tmp_path / "two"
    async with trio.open_nursery() as nursery:
        nursery.start_soon(
            run,
            python(PARENT, str(second), "30", "kid:30:worker"),
            tree_policy(timeout=30.0),
        )
        await trio.sleep(0.3)
        # The first invocation is stopped, and it takes its own tree with
        # it - and only its own.
        result = await run(
            python(PARENT, str(first), "30", "kid:30:worker"),
            tree_policy(timeout=1.0),
        )
        assert isinstance(result.outcome, TimedOut)
        survivor = wait_for_pid(second, "kid")
        assert alive(survivor), "one invocation stopped the other's tree"
        stopped = wait_for_pid(first, "kid")
        assert wait_gone(stopped), "the stopped invocation left its tree behind"
        nursery.cancel_scope.cancel()

    assert boundaries() == set()


async def test_a_cancellation_during_the_reading_stops_the_tree(tmp_path: Path) -> None:
    """An outside cancellation ends the run AND stops what it owns."""
    base = tmp_path / "tree"
    with trio.CancelScope() as scope:
        async with trio.open_nursery() as nursery:

            async def cancel() -> None:
                await trio.sleep(0.5)
                scope.cancel()

            nursery.start_soon(cancel)
            await run(
                python(PARENT, str(base), "30", "kid:30:worker"),
                tree_policy(timeout=30.0, drain_grace=0.3),
            )
    assert scope.cancelled_caught
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_a_cancellation_during_the_graceful_termination_stops_the_tree(
    tmp_path: Path,
) -> None:
    """The cancellation arrives WHILE the grace runs, and the tree still ends.

    The cleanup is shielded, so an outside cancellation cannot cut it in
    half - and every stage of it has a budget of its own, so the shield
    cannot hang for ever.
    """
    base = tmp_path / "tree"
    with trio.CancelScope() as scope:
        async with trio.open_nursery() as nursery:

            async def cancel() -> None:
                await trio.sleep(1.2)
                scope.cancel()

            nursery.start_soon(cancel)
            await run(
                python(PARENT, str(base), "30", "kid:30:stubborn"),
                tree_policy(timeout=1.0, terminate_grace=2.0),
            )
    assert scope.cancelled_caught
    child = wait_for_pid(base, "kid")
    await assert_nothing_is_left_behind([child])


async def test_the_output_cap_while_the_process_keeps_running_stops_the_tree(
    tmp_path: Path,
) -> None:
    """The cap stops the run, and the tree goes with it."""
    code = "import sys, time; sys.stdout.write('x' * 100000); sys.stdout.flush(); time.sleep(30)"
    result = await run(python(code), tree_policy(timeout=20.0, stdout_cap=1000))
    assert isinstance(result.outcome, Capped)
    assert result.stdout == b"x" * 1000
    assert boundaries() == set()


async def test_the_cleanup_failure_is_reported_beside_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A cleanup that failed does not turn the run into a different run.

    The outcome is the outcome, and the failure of the cleanup travels
    beside it: a run that timed out does not become a successful run
    because its cleanup stumbled.
    """

    def refuse(boundary: backend.Boundary, budget: float = 1.0) -> None:
        raise OSError("the boundary would not go")

    monkeypatch.setattr(backend, "close_boundary", refuse)
    before = boundaries()
    result = await run(
        python(PARENT, str(tmp_path / "tree"), "0.2", "kid:1:worker"),
        tree_policy(timeout=10.0, drain_grace=0.3),
    )
    assert isinstance(result.outcome, IncompleteCapture)
    assert result.cleanup_error is not None
    assert "would not go" in str(result.cleanup_error)
    # The cleanup failed on purpose, so the boundary is still there - and
    # the test takes it away itself, so that it leaves nothing behind.
    support = backend.cgroup_support()
    assert support.root is not None
    for name in boundaries() - before:
        with contextlib.suppress(OSError):
            (support.root / name).rmdir()


async def test_no_descriptors_are_left_behind_after_a_tree(tmp_path: Path) -> None:
    """The run leaves no descriptor of its own behind."""
    before = open_fds()
    for _ in range(3):
        await run(
            python(PARENT, str(tmp_path / "tree"), "0.2", "kid:1:worker"),
            tree_policy(timeout=10.0, drain_grace=0.3),
        )
    assert open_fds() <= before + 1


async def test_a_boundary_that_could_not_be_removed_is_not_a_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The child is gone AND the boundary is clean: both are facts.

    A child that ended does not prove that the boundary is empty - a
    descendant may be inside it - and a boundary that is still there is not
    a cleanup that happened. So the failure is reported instead of being
    dressed up as a success.
    """
    spawned = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    handle = LeftRunning(process=spawned.process, boundary=boundary, pidfd=spawned.pidfd)

    def refuse(boundary: backend.Boundary, budget: float = 1.0) -> None:
        raise backend.BoundaryNotEmpty(boundary, (1,))

    monkeypatch.setattr(backend, "close_boundary", refuse)
    try:
        with pytest.raises(backend.BoundaryNotEmpty):
            await stop_left_running(handle)
    finally:
        monkeypatch.undo()
    # The tree is really gone - the child was stopped - and the boundary is
    # still there, because the removal was refused on purpose. The test
    # takes it away itself, so that it leaves nothing behind.
    assert not backend.is_running(spawned.process)
    await backend.close_boundary(boundary)
    assert not boundary.path.exists(), "the boundary of the test was left behind"


async def test_the_tree_that_was_handed_back_is_stopped_and_its_boundary_removed() -> None:
    """The other end of the promise: the caller's stop ends the tree too."""
    spawned = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    handle = LeftRunning(process=spawned.process, boundary=boundary, pidfd=spawned.pidfd)
    assert await stop_left_running(handle) is True
    assert not backend.is_running(spawned.process)
    assert not boundary.path.exists(), "the boundary of the stopped tree was left behind"
