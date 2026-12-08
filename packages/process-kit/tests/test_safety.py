"""The safety of the boundary: what cannot be signalled, and what cannot
be reported as done.

The promises of the owned tree are about OTHER people's processes. A
signal that lands on a stranger is an accident that cannot be undone, and
a cleanup that reports success it did not observe is a lie the caller
cannot see through. So both are pinned here, on real processes.
"""

from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import cast

import pytest
import trio

from process_kit import backend
from process_kit.command import CommandSpec
from process_kit.result import SpawnFailed
from process_kit.runner import run
from process_kit.supervision import DirectChild, OwnedProcessTree, ProcessPolicy, StreamMode

pytestmark = pytest.mark.os

PYTHON = sys.executable

#: A leader that keeps making children while it is asked to end. The
#: children that appear AFTER the first look at the boundary are the ones
#: a single sweep would miss.
FORKING_LEADER = (
    "import os, signal, subprocess, sys, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "kids = []\n"
    "deadline = time.time() + 5\n"
    "while time.time() < deadline:\n"
    "    kids.append(subprocess.Popen([sys.executable, '-c', "
    "'import time; time.sleep(30)']))\n"
    "    time.sleep(0.05)\n"
    "open(sys.argv[1], 'w').write(' '.join(str(k.pid) for k in kids))\n"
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


def boundaries() -> set[str]:
    """The ownership boundaries that are on this host right now."""
    support = backend.cgroup_support()
    if not support.available or support.root is None:
        return set()
    return {path.name for path in support.root.glob("process-kit-*")}


def alive(pid: int) -> bool:
    """Is the process still RUNNING?"""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return raw.rsplit(")", 1)[1].split()[0] != "Z"


@pytest.mark.trio
async def test_a_process_that_is_not_ours_is_not_signalled() -> None:
    """A number outside the boundary is not signalled, and not touched.

    The boundary owns the processes inside it and nothing else. A process
    that belongs to somebody else is not reachable through it, and the
    answer says so instead of guessing.
    """
    boundary = backend.create_boundary()
    stranger = await backend.spawn(python("import time; time.sleep(30)"), child_policy())
    try:
        assert not boundary.holds(stranger.process.pid)
        assert boundary.signal_one(stranger.process.pid, signal.SIGTERM) is False
        assert stranger.process.returncode is None, "the stranger was signalled"
        assert alive(stranger.process.pid), "the stranger was ended"
    finally:
        backend.stop_direct_child(stranger.pidfd)
        await stranger.process.wait()
        close_pipes(stranger)
        await backend.close_boundary(boundary)


@pytest.mark.trio
async def test_a_number_that_was_reused_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A number that changed hands between the two checks is not signalled.

    The process is read BEFORE the descriptor is opened and again AFTER
    it, and the two reads are of the same process or the signal is not
    sent: a number that was given to somebody else in between is the case
    the descriptor cannot help with, and the check is what catches it.
    """
    spawned = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    identities = iter(
        [
            backend._Identity(starttime=1, cgroup=boundary.cgroup_path),
            backend._Identity(starttime=2, cgroup=boundary.cgroup_path),
        ]
    )
    monkeypatch.setattr(backend, "_identity", lambda _pid: next(identities))
    sent: list[int] = []
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda _fd, sig, *args, **kwargs: sent.append(sig)
    )
    try:
        assert boundary.signal_one(spawned.process.pid, signal.SIGTERM) is False
        assert sent == [], "a signal went to a number that had changed hands"
    finally:
        monkeypatch.undo()
        await backend.stop_tree(boundary, 0.0)
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)


@pytest.mark.trio
async def test_a_refused_kill_is_not_replaced_by_a_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the kernel refuses the kill, nothing is done instead.

    The kernel's own kill is the mechanism that stops the whole cgroup in
    one write, and it handles the processes that are on their way in. A
    sweep of the members is a DIFFERENT mechanism, and doing it after the
    kernel refused would be the promise with a different meaning. So the
    cleanup fails, and it says so.
    """
    spawned = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    if not boundary.supports_kill:
        pytest.skip("this kernel has no cgroup.kill")
    real_open = os.open

    def failing_open(path: object, flags: int, *args: object) -> int:
        if isinstance(path, (str, os.PathLike)) and str(path).endswith("cgroup.kill"):
            raise OSError(errno.EIO, "the kernel refused")
        return real_open(path, flags, *args)  # ty: ignore[invalid-argument-type]

    sent: list[int] = []
    monkeypatch.setattr(os, "open", failing_open)
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda _fd, sig, *args, **kwargs: sent.append(sig)
    )
    try:
        with pytest.raises(backend.KillFailed):
            boundary.kill_all()
        assert sent == [], "the refusal was replaced by a sweep of the members"
    finally:
        monkeypatch.undo()
        boundary.kill_all()
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)


@pytest.mark.trio
async def test_a_boundary_without_cgroup_kill_is_not_killed_by_hand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kernel without cgroup.kill does not get a sweep of the members.

    The sweep is safe against a reused number, and it is NOT the same
    mechanism: a process that forks while the sweep runs may survive it,
    and the boundary would not be the whole tree any more. So the kill
    fails and says so, and nothing is killed by hand.
    """
    spawned = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    sent: list[int] = []
    monkeypatch.setattr(
        signal, "pidfd_send_signal", lambda _fd, sig, *args, **kwargs: sent.append(sig)
    )
    monkeypatch.setattr(backend.Boundary, "supports_kill", property(lambda self: False))
    try:
        with pytest.raises(backend.KillFailed):
            boundary.kill_all()
        assert sent == [], "the tree was killed by hand"
    finally:
        monkeypatch.undo()
        await backend.stop_tree(boundary, 0.0)
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)


@pytest.mark.trio
async def test_a_host_without_cgroup_kill_is_not_given_a_weaker_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole tree is stopped by the kernel, and a host without it is refused.

    The boundary is the promise, and the promise is that the WHOLE tree is
    stopped. A kernel without cgroup.kill cannot do that, so the tree is
    not provided there at all - and the refusal says why.
    """
    monkeypatch.setattr(
        backend,
        "cgroup_support",
        lambda: backend.CgroupSupport(
            available=True,
            reason="",
            kill_supported=False,
            root=Path("/sys/fs/cgroup"),
            cgroup_path="/somewhere",
        ),
    )
    with pytest.raises(backend.OwnershipUnavailable) as caught:
        backend.create_boundary()
    assert "cgroup.kill" in str(caught.value)


@pytest.mark.trio
async def test_the_command_does_not_run_on_a_host_that_cannot_stop_a_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused boundary is a spawn failure, and the command never starts."""
    monkeypatch.setattr(
        backend,
        "cgroup_support",
        lambda: backend.CgroupSupport(
            available=True,
            reason="",
            kill_supported=False,
            root=Path("/sys/fs/cgroup"),
            cgroup_path="/somewhere",
        ),
    )
    result = await run(python("print('ran')"), tree_policy())
    assert isinstance(result.outcome, SpawnFailed)
    assert result.stdout == b""


@pytest.mark.trio
async def test_a_boundary_that_cannot_be_read_is_not_an_empty_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A boundary that cannot be read is UNKNOWN, and unknown is not empty.

    Only the absence of the boundary is a fact about the processes inside
    it. Every other error - a right that is missing, a device that is
    unwell - leaves the answer unknown, and an unknown answer is a
    cleanup failure and not a success.
    """
    boundary = backend.create_boundary()
    real_read_text = pathlib.Path.read_text

    def failing(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == "cgroup.events":
            raise PermissionError(errno.EACCES, "the right is missing")
        return real_read_text(self, *args, **kwargs)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(pathlib.Path, "read_text", failing)
    try:
        with pytest.raises(backend.BoundaryUnreadable):
            boundary.is_empty()
        with pytest.raises(backend.BoundaryUnreadable):
            await backend.close_boundary(boundary)
        assert boundary.path.is_dir(), "the boundary was taken away unread"
    finally:
        monkeypatch.undo()
        await backend.close_boundary(boundary)


@pytest.mark.trio
async def test_a_boundary_that_is_gone_is_empty() -> None:
    """The absence of the boundary IS a fact: nothing can be inside it."""
    boundary = backend.create_boundary()
    boundary.remove()
    assert boundary.members() == ()
    assert boundary.is_empty()


@pytest.mark.trio
async def test_a_process_that_appears_during_the_grace_is_stopped_too(
    tmp_path: Path,
) -> None:
    """The boundary is looked at again and again while the grace passes.

    A descendant that is forked while the tree is being stopped is a
    descendant of the tree, and it is stopped with it: the sweep reads the
    members again and again, so a child that appears after the first look
    is asked to end as well.
    """
    record = tmp_path / "kids"
    spawned = await backend.spawn(python(FORKING_LEADER, str(record)), tree_policy())
    boundary = spawned.boundary
    assert boundary is not None
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and len(boundary.members()) < 3:
            await trio.sleep(0.02)
        assert len(boundary.members()) >= 3, "the leader never made its children"
        await backend.stop_tree(boundary, 0.5)
        assert boundary.is_empty(), "a descendant that appeared during the grace survived"
    finally:
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(boundary)


@pytest.mark.trio
async def test_the_spawn_does_not_hang_in_a_threaded_application() -> None:
    """The spawn runs no Python code in the child, so a locked mutex in
    another thread cannot stop it.

    A callback after the fork would run in a child that inherited the
    state of every other thread, and a mutex that was locked at that moment
    would never be unlocked. The launcher does a few system calls and
    nothing else, so the lock below is only a lock.
    """
    lock = threading.Lock()
    holding = threading.Event()

    def hold() -> None:
        lock.acquire()
        holding.set()
        time.sleep(2)
        lock.release()

    thread = threading.Thread(target=hold)
    thread.start()
    assert holding.wait(5), "the other thread never took the lock"
    try:
        spawned = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
        assert spawned.boundary is not None
        await backend.stop_tree(spawned.boundary, 0.0)
        await spawned.process.wait()
        close_pipes(spawned)
        with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
            await backend.close_boundary(spawned.boundary)
    finally:
        thread.join()


@pytest.mark.trio
async def test_a_cancellation_during_the_spawn_leaves_no_boundary() -> None:
    """A spawn that is cancelled leaves nothing behind.

    The boundary is made before the child is started, so a cancellation
    between the two has to take the boundary with it.
    """
    with trio.move_on_after(0):
        await run(python("import time; time.sleep(30)"), tree_policy(timeout=10.0))
    assert boundaries() == set(), "a boundary was left behind by a cancelled spawn"


def test_a_probe_that_cannot_be_removed_is_not_a_passed_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check that leaves litter behind is not a check that passed.

    The probe creates a cgroup and takes it away again. If it cannot be
    taken away, the host has told us something, and the answer says that
    the boundary is not available - rather than pretending the probe was
    never there.
    """
    real_rmdir = pathlib.Path.rmdir
    probes: list[Path] = []

    def failing(self: Path, *args: object, **kwargs: object) -> None:
        if self.name.startswith("process-kit-probe-"):
            probes.append(self)
            raise OSError(errno.EBUSY, "the probe is busy")
        return real_rmdir(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "rmdir", failing)
    try:
        support = backend.cgroup_support()
        assert support.available is False, "a probe that stayed behind was a passed check"
        assert "probe" in support.reason
    finally:
        monkeypatch.undo()
        for probe in probes:
            with contextlib.suppress(OSError):
                real_rmdir(probe)


def test_the_mount_table_is_read_with_its_root_and_its_mount_point() -> None:
    """The parser keeps the two fields that are not the same.

    The ROOT of the mount is the part of the hierarchy the mount exposes,
    and the MOUNT POINT is where that part is visible. A subtree that is
    mounted somewhere else, or a namespace that shows only a part of the
    hierarchy, has a root that is not the root of the hierarchy.
    """
    table = (
        "29 23 0:26 / /sys rw,nosuid,nodev,noexec shared:7 - sysfs sysfs rw\n"
        "31 23 0:30 / /sys/fs/cgroup rw,nosuid,nodev,noexec shared:9 - cgroup2 cgroup2 rw\n"
    )
    mount = backend.parse_mountinfo(table)
    assert mount is not None
    assert mount.root == "/"
    assert mount.mountpoint == Path("/sys/fs/cgroup")
    assert mount.directory_of("/user.slice/app") == Path("/sys/fs/cgroup/user.slice/app")


def test_a_mount_of_a_subtree_is_read_with_its_root() -> None:
    """A subtree that is mounted somewhere else has a root of its own."""
    table = (
        "41 23 0:30 /user.slice/user-1000.slice /mnt/mine rw,nosuid,nodev shared:3 "
        "- cgroup2 cgroup2 rw\n"
    )
    mount = backend.parse_mountinfo(table)
    assert mount is not None
    assert mount.root == "/user.slice/user-1000.slice"
    assert mount.mountpoint == Path("/mnt/mine")
    assert mount.directory_of("/user.slice/user-1000.slice/app") == Path("/mnt/mine/app")
    assert mount.directory_of("/user.slice/user-1000.slice") == Path("/mnt/mine")
    # A cgroup that the mount does not expose has no path here: it is not
    # visible, and there is no honest path to it.
    assert mount.directory_of("/other.slice/app") is None


def test_a_namespace_that_shows_a_part_of_the_hierarchy_is_read() -> None:
    """A cgroup namespace shows the hierarchy from its own root."""
    table = "51 23 0:30 / /sys/fs/cgroup rw,nosuid,nodev shared:5 - cgroup2 cgroup2 rw\n"
    mount = backend.parse_mountinfo(table)
    assert mount is not None
    assert mount.root == "/"
    assert mount.directory_of("/") == Path("/sys/fs/cgroup")
    assert mount.directory_of("/app") == Path("/sys/fs/cgroup/app")


def test_the_escapes_of_the_mount_table_are_decoded() -> None:
    """A path with a space in it is written escaped, and read back."""
    table = "61 23 0:30 /with\\040space /mnt/with\\040space rw shared:7 - cgroup2 cgroup2 rw\n"
    mount = backend.parse_mountinfo(table)
    assert mount is not None
    assert mount.root == "/with space"
    assert mount.mountpoint == Path("/mnt/with space")


def test_a_mount_table_without_the_unified_hierarchy_has_no_mount() -> None:
    """A host without cgroup v2 has no mount for it."""
    table = "29 23 0:26 / /sys rw,nosuid,nodev,noexec shared:7 - sysfs sysfs rw\n"
    assert backend.parse_mountinfo(table) is None


def test_the_mount_that_holds_this_process_is_the_one_that_is_used() -> None:
    """A host may mount the hierarchy more than once, and the FIRST is not it.

    A bind of a subtree next to the whole hierarchy is two mounts of the
    same thing, and only one of them shows the cgroup this process is in.
    The mount that is used is the one that shows it, and the most specific
    of those - the one whose root is the longest, because the root is how
    much of the hierarchy the mount shows.
    """
    table = (
        "29 23 0:30 / /sys/fs/cgroup rw,nosuid,nodev,noexec shared:9 - cgroup2 cgroup2 rw\n"
        "41 23 0:30 /user.slice/user-1000.slice /mnt/mine rw,nosuid,nodev,noexec shared:3 "
        "- cgroup2 cgroup2 rw\n"
    )
    mount = backend.parse_mountinfo(table, "/user.slice/user-1000.slice/app")
    assert mount is not None
    assert mount.mountpoint == Path("/mnt/mine"), "the wrong mount was used"
    assert mount.directory_of("/user.slice/user-1000.slice/app") == Path("/mnt/mine/app")
    # A membership that the subtree does not show is still shown by the
    # mount of the whole hierarchy.
    whole = backend.parse_mountinfo(table, "/other.slice/app")
    assert whole is not None
    assert whole.mountpoint == Path("/sys/fs/cgroup")
    # And a membership that NO mount shows has no mount at all: there is no
    # honest path to it.
    only_a_subtree = (
        "41 23 0:30 /user.slice/user-1000.slice /mnt/mine rw,nosuid,nodev,noexec shared:3 "
        "- cgroup2 cgroup2 rw\n"
    )
    assert backend.parse_mountinfo(only_a_subtree, "/other.slice/app") is None
    # And without a membership there is nothing to choose by.
    first = backend.parse_mountinfo(table)
    assert first is not None
    assert first.mountpoint == Path("/sys/fs/cgroup")


def test_the_capability_probe_opens_the_kill_before_it_promises_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preflight does what the cleanup will have to do.

    A `cgroup.kill` that is there and may not be written is not a
    capability: the write would fail with EACCES at the moment it is
    needed, and the preflight would have promised the opposite. So the
    probe OPENS the file of a throwaway boundary - the open is not a kill,
    and the write is what kills.
    """
    real_open = os.open

    def failing_open(path: object, flags: int, *args: object) -> int:
        if isinstance(path, (str, os.PathLike)) and str(path).endswith("cgroup.kill"):
            raise OSError(errno.EACCES, "not writable by this user")
        return real_open(path, flags, *args)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(os, "open", failing_open)
    support = backend.cgroup_support()
    assert support.kill_supported is False, "a kill that cannot be written was promised"
    assert "cgroup.kill" in support.kill_reason
    # And the tree is refused on such a host: the spawn does not run a
    # command that cannot be stopped as a whole.
    with pytest.raises(backend.OwnershipUnavailable):
        backend.create_boundary()


def test_the_launcher_that_was_never_released_says_so() -> None:
    """A launcher whose gate closed is not an exit status of 126.

    The launcher ends with 126 when the gate closes, and 126 is also what
    it ends with when the command could not be executed. Without a marker
    the two are one fact, and a spawn that never ran the command would be
    reported as a command that chose 126.
    """
    gate_read, gate_write = os.pipe()
    report_read, report_write = os.pipe()
    os.close(gate_write)
    try:
        finished = subprocess.run(
            [
                sys.executable,
                "-c",
                backend._LAUNCHER,
                str(gate_read),
                str(report_write),
                "true",
            ],
            pass_fds=(gate_read, report_write),
            capture_output=True,
        )
        assert finished.returncode == 126
        assert os.read(report_read, 100) == b"gate", "the launcher did not report the gate"
    finally:
        os.close(gate_read)
        os.close(report_read)
        os.close(report_write)


@pytest.mark.trio
async def test_the_command_does_not_run_on_a_host_whose_kill_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that cannot kill the tree does not get the tree."""
    real_open = os.open

    def failing_open(path: object, flags: int, *args: object) -> int:
        if isinstance(path, (str, os.PathLike)) and str(path).endswith("cgroup.kill"):
            raise OSError(errno.EACCES, "not writable by this user")
        return real_open(path, flags, *args)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(os, "open", failing_open)
    before = boundaries()
    result = await run(python("import time; time.sleep(30)"), tree_policy(timeout=10.0))
    assert isinstance(result.outcome, SpawnFailed), "the command ran on a host that cannot stop it"
    assert boundaries() == before, "a boundary was left behind by a refused spawn"


@pytest.mark.trio
@pytest.mark.parametrize("failing_call", [0, 1])
async def test_a_pipe_that_cannot_be_made_leaves_no_boundary(
    monkeypatch: pytest.MonkeyPatch,
    failing_call: int,
) -> None:
    """A setup that fails takes the boundary with it.

    The boundary is made BEFORE the pipes, and a pipe that cannot be made
    is a setup that failed - and a boundary left behind by a failed setup
    is a directory that nobody owns any more. The first pipe is already
    open when the second one is made, so it is closed as well.
    """
    real_pipe = backend._pipe
    made: list[int] = []

    def failing_pipe() -> tuple[int, int]:
        if len(made) == failing_call:
            raise OSError(errno.EIO, "the pipe could not be made")
        made.append(1)
        return real_pipe()

    monkeypatch.setattr(backend, "_pipe", failing_pipe)
    before = boundaries()
    fds_before = len(os.listdir("/proc/self/fd"))
    with pytest.raises(OSError):
        await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    assert boundaries() == before, "the boundary of a failed setup was left behind"
    assert len(os.listdir("/proc/self/fd")) <= fds_before, "a descriptor was left behind"


@pytest.mark.trio
async def test_two_trees_do_not_share_a_boundary() -> None:
    """Two invocations own two boundaries, and stopping one stops one."""
    first = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    second = await backend.spawn(python("import time; time.sleep(30)"), tree_policy())
    assert first.boundary is not None
    assert second.boundary is not None
    assert first.boundary.path != second.boundary.path
    try:
        await backend.stop_tree(first.boundary, 0.0)
        assert first.boundary.is_empty(), "the first tree was not stopped"
        assert not second.boundary.is_empty(), "the second tree was stopped as well"
        assert alive(second.process.pid), "the second tree was stopped as well"
    finally:
        await backend.stop_tree(second.boundary, 0.0)
        for spawned in (first, second):
            await spawned.process.wait()
            close_pipes(spawned)
            assert spawned.boundary is not None
            with contextlib.suppress(backend.BoundaryNotEmpty, OSError):
                await backend.close_boundary(spawned.boundary)
