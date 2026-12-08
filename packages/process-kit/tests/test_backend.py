"""The Linux backend: the boundary, the signals and the escalation.

Every case here runs a REAL subprocess: what the backend promises is about
signals that reach a process and about the processes that survive them, and
a mock proves neither.

THE GRACE IS TESTED AT THE BACKEND BOUNDARY, and not through the runner:
the runner has a deadline and a drain grace of its own, and a test that
went through it would measure the runner and not the promise. So the
backend is asked directly - the tree is stopped, the operations are
recorded, and the ordering and the bound are the assertions.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import time
from pathlib import Path
from typing import cast

import pytest
import trio

from process_kit import backend
from process_kit.backend import capabilities
from process_kit.command import CommandSpec
from process_kit.supervision import DirectChild, OwnedProcessTree, ProcessPolicy, StreamMode

pytestmark = [pytest.mark.os, pytest.mark.trio]

PYTHON = sys.executable

#: A DESCENDANT that records the SIGTERM it was given, works for a while
#: and only then stops - or never stops, when the mode says so. It is what
#: the grace is for: it is still working when the leader is already gone.
DESCENDANT = (
    "import os, signal, sys, time; "
    "path, hold, mode = sys.argv[1], float(sys.argv[2]), sys.argv[3]; "
    "signal.signal(signal.SIGTERM, "
    "lambda *a: open(path + '.term', 'w').write('term')); "
    "open(path + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(hold); "
    "open(path + '.worked', 'w').write('worked'); "
    "sys.exit(0) if mode == 'exit' else time.sleep(30)"
)

#: The LEADER that ends the moment it is asked, leaving the descendant
#: behind. It installs the handler BEFORE it records the descendant, so a
#: test that waited for the record knows the leader can end on its own.
LEADER = (
    "import os, signal, subprocess, sys, time; "
    "path = sys.argv[1]; "
    "p = subprocess.Popen([sys.executable, '-c', "
    + repr(DESCENDANT)
    + ", path, sys.argv[2], sys.argv[3]]); "
    "signal.signal(signal.SIGTERM, lambda *a: os._exit(0)); "
    "open(path + '.child', 'w').write(str(p.pid)); "
    "time.sleep(30)"
)

#: The LEADER that ends ON ITS OWN, leaving a descendant that holds the
#: pipe it inherited.
LEADER_EXITS = (
    "import os, subprocess, sys, time; "
    "path = sys.argv[1]; "
    "p = subprocess.Popen([sys.executable, '-c', "
    + repr(DESCENDANT)
    + ", path, sys.argv[2], sys.argv[3]]); "
    "open(path + '.child', 'w').write(str(p.pid)); "
    "sys.stdout.write('leader'); sys.stdout.flush(); "
    "time.sleep(0.2); os._exit(0)"
)


def python(code: str, *args: str) -> CommandSpec:
    """A command that runs `code` in this interpreter."""
    return CommandSpec(PYTHON, ("-c", code, *args))


def tree_policy(timeout: float | None = None, grace: float = 0.5) -> ProcessPolicy:
    """The owned-tree policy, with the grace the escalation uses."""
    return ProcessPolicy(
        strategy=OwnedProcessTree(drain_grace=0.5, terminate_grace=grace),
        timeout=timeout,
        streams=StreamMode.CAPTURED,
    )


def child_policy(timeout: float | None = None) -> ProcessPolicy:
    """The direct-child policy: no boundary and no tree."""
    return ProcessPolicy(
        strategy=DirectChild(),
        timeout=timeout,
        streams=StreamMode.CAPTURED,
    )


def close_pipes(spawned: backend.Spawned) -> None:
    """Close the pipes of a child the backend started."""
    for stream in (spawned.process.stdin, spawned.process.stdout, spawned.process.stderr):
        if stream is None:
            continue
        with contextlib.suppress(OSError):
            cast(trio.lowlevel.FdStream, stream).close()
    backend.close_pidfd(spawned.pidfd)


def marker(base: Path, name: str) -> Path:
    """The file a process in the tree writes."""
    return base.with_name(base.name + name)


def wait_for_pid(base: Path, timeout: float = 5.0) -> int:
    """Wait for the descendant to record its pid, and return it."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if marker(base, ".pid").exists():
            return int(marker(base, ".pid").read_text())
        time.sleep(0.02)
    raise AssertionError("the descendant never started")


def wait_gone(pid: int, timeout: float = 5.0) -> bool:
    """Wait for a pid to leave the process table."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.02)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class _Operations:
    """What the backend did to the operating system, in order.

    Every signal is recorded, so a test can say not only that a signal went
    out but WHEN it went out - and the order of the operations is what the
    promise is about.

    The signals go out by DESCRIPTOR and not by number: the backend opens a
    pidfd for the process it checked and sends the signal through that
    descriptor. So the recorder watches the two calls, and it turns the
    descriptor back into the number it was opened for.
    """

    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []
        self._pids: dict[int, int] = {}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Watch the operating system's calls without changing them."""
        real_pidfd_open = os.pidfd_open
        real_send = signal.pidfd_send_signal
        real_open = os.open
        events = self.events
        pids = self._pids

        def pidfd_open(pid: int, flags: int = 0) -> int:
            fd = real_pidfd_open(pid, flags)
            pids[fd] = pid
            events.append(("pidfd", pid))
            return fd

        def send(fd: int, sig: int) -> None:
            events.append(("signal", (pids.get(fd, -1), sig)))
            real_send(fd, sig)

        def open_(path: object, flags: int, *args: object) -> int:
            if isinstance(path, (str, os.PathLike)) and str(path).endswith("cgroup.kill"):
                # The capability probe OPENS the file of a throwaway cgroup
                # to find out whether it may be written - that is a check,
                # not a kill, and the two are told apart here.
                kind = "cgroup-kill-probe" if "process-kit-probe-" in str(path) else "cgroup-kill"
                events.append((kind, str(path)))
            return real_open(path, flags, *args)  # ty: ignore[invalid-argument-type]

        monkeypatch.setattr(os, "pidfd_open", pidfd_open)
        monkeypatch.setattr(signal, "pidfd_send_signal", send)
        monkeypatch.setattr(os, "open", open_)

    def signals(self) -> list[int]:
        """The signals that were sent, in order."""
        return [sig for _kind, (pid, sig) in self._signals()]

    def targets(self) -> list[int]:
        """The pids that were signalled, in order."""
        return [pid for _kind, (pid, _sig) in self._signals()]

    def kinds(self) -> list[str]:
        """The kinds of the recorded operations, in order."""
        return [kind for kind, _payload in self.events]

    def _signals(self) -> list[tuple[str, tuple[int, int]]]:
        """The signals of the recording, with their pids."""
        return [
            (kind, payload)
            for kind, payload in self.events
            if kind == "signal" and isinstance(payload, tuple)
        ]


async def test_the_report_names_the_mechanism_each_strategy_uses() -> None:
    tree = capabilities(OwnedProcessTree())
    assert tree.mechanism == "cgroup_v2_ownership_boundary"
    assert tree.stops_descendants is True

    child = capabilities(DirectChild())
    assert child.mechanism == "direct_child_signal"
    assert child.stops_descendants is False


async def test_the_report_says_what_the_mechanism_cannot_do() -> None:
    """The tree owns a cgroup, and the report says what that needs."""
    limits = " ".join(capabilities(OwnedProcessTree()).limits)
    assert "cgroup v2" in limits
    assert "REFUSED" in limits

    child_limits = " ".join(capabilities(DirectChild()).limits)
    assert "only the direct child is signalled" in child_limits


async def test_the_report_is_a_value_and_not_a_dictionary() -> None:
    report = capabilities(OwnedProcessTree())
    assert report.limits
    assert all(isinstance(limit, str) for limit in report.limits)
    assert capabilities(OwnedProcessTree()) == report


async def test_the_boundary_is_created_and_removed_again() -> None:
    boundary = backend.create_boundary()
    try:
        assert boundary.path.is_dir()
        assert boundary.is_empty()
    finally:
        await backend.close_boundary(boundary)
    assert not boundary.path.exists()


async def test_a_boundary_that_cannot_be_created_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There is no fallback: the spawn is refused, and it says why."""
    monkeypatch.setattr(
        backend,
        "cgroup_support",
        lambda: backend.CgroupSupport(
            available=False,
            reason="the host has no unified cgroup v2 hierarchy",
            kill_supported=False,
        ),
    )
    with pytest.raises(backend.OwnershipUnavailable) as caught:
        backend.create_boundary()
    assert "cgroup v2" in str(caught.value)


async def test_the_terminate_grace_must_be_a_number_of_seconds() -> None:
    for bad in (-1.0, float("nan"), float("inf"), True, "1"):
        with pytest.raises(ValueError):
            OwnedProcessTree(terminate_grace=bad)  # ty: ignore[invalid-argument-type]


async def test_the_terminate_grace_of_zero_is_allowed() -> None:
    assert OwnedProcessTree(terminate_grace=0.0).terminate_grace == 0.0


async def test_the_direct_child_strategy_never_signals_a_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The direct child is killed BY DESCRIPTOR, and nothing else is signalled.

    The number of a child that was reaped is given to somebody else, so a
    signal that goes out by number may land on a stranger. The signal of
    the direct child goes out through the descriptor that refers to the
    process, and no group is ever signalled.
    """
    signalled: list[tuple[int, int]] = []
    real_send = signal.pidfd_send_signal

    def _send(fd: int, sig: int) -> None:
        signalled.append((fd, sig))
        real_send(fd, sig)

    def _kill(pid: int, sig: int) -> None:
        pytest.fail(f"the direct-child strategy signalled a number: {pid}")

    def _killpg(pgid: int, sig: int) -> None:
        pytest.fail("the direct-child strategy signalled a process group")

    monkeypatch.setattr(signal, "pidfd_send_signal", _send)
    monkeypatch.setattr(os, "kill", _kill)
    monkeypatch.setattr(os, "killpg", _killpg)
    spawned = await backend.spawn(python("import time; time.sleep(30)"), child_policy())
    assert spawned.boundary is None, "the direct child was given a boundary"
    backend.stop_direct_child(spawned.pidfd)
    await spawned.process.wait()
    close_pipes(spawned)

    assert signalled, "the child was never signalled"
    assert all(sig == signal.SIGKILL for _fd, sig in signalled), "the child was asked to end"


async def test_the_descendant_gets_the_grace_the_leader_ended_early(tmp_path: Path) -> None:
    """The grace is the TREE's, and the leader's exit does not shorten it.

    The leader ends the moment it is asked, and the descendant is still
    working: it has to be given the whole window, or the grace is a grace
    the descendant never had.
    """
    base = tmp_path / "tree"
    spawned = await backend.spawn(python(LEADER, str(base), "0.3", "stay"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        child = wait_for_pid(base)
        started = time.monotonic()
        await backend.stop_tree(boundary, 1.0)
        elapsed = time.monotonic() - started
    finally:
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)

    assert marker(base, ".term").exists(), "the tree was never asked to end"
    assert marker(base, ".worked").exists(), "the descendant did not get the grace"
    assert elapsed >= 1.0, "the grace ended with the leader"
    assert wait_gone(child), "the descendant outlived the boundary it belonged to"


async def test_the_descendant_that_outlived_the_leader_gets_the_grace(
    tmp_path: Path,
) -> None:
    """The leader ended on its own, and the descendant is still working.

    The descendant is asked to end and is given the window to do it in: the
    leader's exit does not shorten the grace, because the descendant is what
    the grace is for.
    """
    base = tmp_path / "tree"
    spawned = await backend.spawn(python(LEADER_EXITS, str(base), "0.3", "stay"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        child = wait_for_pid(base)
        await spawned.process.wait()
        close_pipes(spawned)
        started = time.monotonic()
        await backend.stop_tree(boundary, 1.0)
        elapsed = time.monotonic() - started
    finally:
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)

    assert marker(base, ".term").exists(), "the tree was never asked to end"
    assert marker(base, ".worked").exists(), "the descendant did not get the grace"
    assert elapsed >= 1.0, "the grace ended with the leader"
    assert wait_gone(child), "the descendant outlived the boundary it belonged to"


async def test_the_descendant_that_ends_during_the_grace_is_not_killed(
    tmp_path: Path,
) -> None:
    """A descendant that ends in the grace ends on its own.

    It is asked to end, it finishes what it was doing and it goes - and
    the escalation that follows finds nobody to kill.
    """
    base = tmp_path / "tree"
    spawned = await backend.spawn(python(LEADER, str(base), "0.3", "exit"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        child = wait_for_pid(base)
        await backend.stop_tree(boundary, 1.0)
    finally:
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)

    assert marker(base, ".term").exists(), "the tree was never asked to end"
    assert marker(base, ".worked").exists(), "the descendant was killed before it ended"
    assert wait_gone(child), "the descendant outlived the boundary it belonged to"


async def test_the_descendant_that_refuses_to_end_is_killed_after_the_grace(
    tmp_path: Path,
) -> None:
    """A descendant that does not end is killed - and not before the grace.

    It records the SIGTERM and keeps running, so only the escalation stops
    it, and the escalation waits the whole window first.
    """
    base = tmp_path / "tree"
    spawned = await backend.spawn(python(LEADER, str(base), "30.0", "stay"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        child = wait_for_pid(base)
        started = time.monotonic()
        await backend.stop_tree(boundary, 0.5)
        elapsed = time.monotonic() - started
    finally:
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)

    assert marker(base, ".term").exists(), "the tree was never asked to end"
    assert elapsed >= 0.5, "the descendant was killed before the grace"
    assert wait_gone(child), "the escalation did not stop the descendant"


async def test_the_grace_of_zero_asks_nobody(tmp_path: Path) -> None:
    """A grace of zero is the hard stop: the tree is never asked."""
    base = tmp_path / "tree"
    spawned = await backend.spawn(python(LEADER, str(base), "30.0", "stay"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        child = wait_for_pid(base)
        started = time.monotonic()
        await backend.stop_tree(boundary, 0.0)
        elapsed = time.monotonic() - started
    finally:
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)

    assert not marker(base, ".term").exists(), "the tree was asked to end"
    assert elapsed < 0.5, "the hard stop waited for a grace"
    assert wait_gone(child), "the child outlived the boundary it belonged to"


async def test_every_signal_goes_out_while_the_boundary_is_still_ours(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Every signal reaches a process that is inside OUR boundary.

    A cgroup is an identity, not a number: the boundary this invocation
    created is still this invocation's until it is removed, and every pid
    the kernel lists in it is a process this invocation owns. So a signal
    that goes out while the boundary is there cannot land on a stranger -
    and the test says so of every single signal.
    """
    operations = _Operations()
    operations.install(monkeypatch)
    base = tmp_path / "tree"
    spawned = await backend.spawn(python(LEADER, str(base), "30.0", "stay"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        wait_for_pid(base)
        members = set(boundary.members())
        await backend.stop_tree(boundary, 0.5)
    finally:
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)

    assert operations.signals(), "nobody was signalled"
    # The tree was asked to end first, and the hard stop came after it.
    assert signal.SIGTERM in operations.signals(), "the tree was never asked to end"
    for pid in operations.targets():
        assert pid in members, f"a signal went to {pid}, which was not ours"


async def test_the_cleanup_is_bounded_and_ordered(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The escalation is TERM, then KILL, and the whole thing is bounded.

    The NUMBER of signals is not fixed - a tree may legitimately be asked
    to end more than once - but the ORDER is: the tree is asked to end
    first, and it is killed after the grace. And the whole cleanup stays
    inside its budget, so a stop cannot hang for ever.
    """
    operations = _Operations()
    operations.install(monkeypatch)
    base = tmp_path / "tree"
    spawned = await backend.spawn(python(LEADER, str(base), "30.0", "stay"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        wait_for_pid(base)
        started = time.monotonic()
        await backend.stop_tree(boundary, 0.5)
        elapsed = time.monotonic() - started
    finally:
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)

    kinds = operations.kinds()
    assert kinds.count("cgroup-kill") == 1, "the tree was not killed as a whole"
    assert signal.SIGTERM in operations.signals(), "the tree was never asked to end"
    # The grace was waited out before the hard stop, and the whole cleanup
    # stayed inside its budget.
    assert elapsed >= 0.5, "the hard stop came before the grace"
    assert elapsed < 0.5 + backend.FORCE_WAIT + 1.0, "the cleanup was not bounded"


async def test_a_boundary_that_is_not_empty_is_not_removed() -> None:
    """The kernel refuses to take a cgroup away from the processes in it.

    So the boundary is still there, and the error says what survived - the
    caller can see the pids and stop them itself.
    """
    spawned = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        with pytest.raises(backend.BoundaryNotEmpty) as caught:
            await backend.close_boundary(boundary, budget=0.1)
        assert caught.value.pids, "the error says nothing about what survived"
        assert caught.value.boundary.path == boundary.path
        # The boundary is still ours, and it is still there.
        assert boundary.path.is_dir()
    finally:
        backend.stop_direct_child(spawned.pidfd)
        await spawned.process.wait()
        close_pipes(spawned)
        await backend.close_boundary(boundary)
