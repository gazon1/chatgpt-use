"""The cgroup v2 ownership boundary: what it keeps, and what it cannot.

Every case here runs a REAL process: the boundary is a promise about the
processes that are inside it, and a mock proves nothing about a process
that calls `setsid()`.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path

import pytest

from process_kit import backend
from process_kit.backend import Boundary

pytestmark = pytest.mark.os

PYTHON = sys.executable

#: A child that reports the cgroup it is in and then waits. It reads its
#: OWN cgroup, so the answer comes from the kernel and not from us.
REPORTS = (
    "import os, sys, time; "
    "open(sys.argv[1], 'w').write(open('/proc/self/cgroup').read()); "
    "open(sys.argv[1] + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(30)"
)

#: A child that leaves its session and its process group, and forks a
#: child of its own. A process group cannot keep either of them; a cgroup
#: keeps both.
LEAVES = (
    "import os, subprocess, sys, time; "
    "os.setsid(); "
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(open('/proc/self/cgroup').read()); "
    "open(sys.argv[1] + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(30)"
)


@pytest.fixture
def boundary() -> Generator[Boundary]:
    """A boundary of this invocation, removed when the test is over."""
    support = backend.cgroup_support()
    if not support.available:
        pytest.skip(f"the host has no ownership boundary: {support.reason}")
    if not support.kill_supported:
        pytest.skip("this kernel has no cgroup.kill, and no tree is provided here")
    made = backend.create_boundary()
    try:
        yield made
    finally:
        made.kill_all()
        for _ in range(200):
            if made.is_empty():
                break
            time.sleep(0.02)
        with contextlib.suppress(OSError):
            made.remove()


#: A launcher that waits for the gate before it runs the command.
#:
#: The child is PLACED in the boundary while it waits, and the gate opens
#: afterwards: the command never runs outside the boundary, not even for
#: the moment between the two. This is the order the backend itself uses,
#: and it is here because a callback after the fork would run Python code
#: in a child that may have inherited a locked mutex from another thread.
GATE = "import os, sys\nos.read(int(sys.argv[1]), 1)\nos.execv(sys.argv[2], sys.argv[2:])\n"


def spawn(code: str, *args: str, into: Boundary | None = None) -> subprocess.Popen[bytes]:
    """Start a child, and put it into the boundary when there is one."""
    argv = [PYTHON, "-c", code, *args]
    if into is None:
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    gate_read, gate_write = os.pipe()
    try:
        child = subprocess.Popen(
            [PYTHON, "-c", GATE, str(gate_read), *argv],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(gate_read,),
        )
    finally:
        os.close(gate_read)
    backend.place(into, child.pid)
    os.write(gate_write, b"1")
    os.close(gate_write)
    return child


def read(path: Path) -> str:
    """The contents of a file, once it is there AND has something in it.

    The child creates the file and writes into it, and the file exists a
    moment before the write is in it - so an empty answer is not an
    answer, and the wait goes on.
    """
    for _ in range(500):
        try:
            text = path.read_text()
        except OSError:
            time.sleep(0.02)
            continue
        if text:
            return text
        time.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


def test_the_host_says_what_it_offers() -> None:
    support = backend.cgroup_support()
    assert isinstance(support.available, bool)
    assert isinstance(support.kill_supported, bool)
    if support.available:
        assert support.reason == ""
        assert support.root is not None
    else:
        assert support.reason


def test_a_boundary_is_created_under_the_cgroup_of_this_process() -> None:
    support = backend.cgroup_support()
    if not support.available:
        pytest.skip(f"the host has no ownership boundary: {support.reason}")
    made = backend.create_boundary()
    try:
        assert made.path.is_dir()
        # The boundary is inside the hierarchy, and under the cgroup THIS
        # process belongs to - not at the root of the mount, where the
        # processes of the whole machine live.
        assert str(made.path).startswith(str(support.root))
        assert made.path.parent == support.root
        mount = backend._unified_mount()
        assert mount is not None
        assert made.path.parent != mount.mountpoint
        assert made.path.name.startswith("process-kit-")
    finally:
        made.remove()


def test_the_probe_of_the_capability_check_leaves_nothing_behind() -> None:
    support = backend.cgroup_support()
    if not support.available:
        pytest.skip(f"the host has no ownership boundary: {support.reason}")
    root = support.root
    assert root is not None
    before = {path.name for path in root.glob("process-kit-probe-*")}
    backend.cgroup_support()
    after = {path.name for path in root.glob("process-kit-probe-*")}
    assert before == after


def test_the_child_is_in_the_boundary_before_it_runs(boundary: Boundary, tmp_path: Path) -> None:
    record = tmp_path / "child"
    child = spawn(REPORTS, str(record), into=boundary)
    try:
        answer = read(record)
        assert boundary.path.name in answer
        assert str(child.pid) in read(tmp_path / "child.pid")
    finally:
        boundary.kill_all()
        child.wait(timeout=10)


def test_a_descendant_that_leaves_its_session_is_still_inside(
    boundary: Boundary, tmp_path: Path
) -> None:
    record = tmp_path / "child"
    child = spawn(LEAVES, str(record), into=boundary)
    try:
        answer = read(record)
        assert boundary.path.name in answer
        # The grandchild is inside too: it was forked after the leader had
        # left its session, and it is still in the boundary.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if len(boundary.members()) >= 2:
                break
            time.sleep(0.02)
        assert len(boundary.members()) >= 2
    finally:
        boundary.kill_all()
        child.wait(timeout=10)


def test_the_boundary_is_emptied_by_the_kill(boundary: Boundary, tmp_path: Path) -> None:
    record = tmp_path / "child"
    child = spawn(REPORTS, str(record), into=boundary)
    read(record)
    assert boundary.members()
    boundary.kill_all()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not boundary.is_empty():
        time.sleep(0.02)
    assert boundary.is_empty()
    child.wait(timeout=10)


def test_a_boundary_with_a_process_in_it_is_not_removed(boundary: Boundary, tmp_path: Path) -> None:
    record = tmp_path / "child"
    child = spawn(REPORTS, str(record), into=boundary)
    read(record)
    with pytest.raises(OSError):
        boundary.remove()
    boundary.kill_all()
    child.wait(timeout=10)


def test_the_boundary_is_removed_when_it_is_empty(boundary: Boundary, tmp_path: Path) -> None:
    record = tmp_path / "child"
    child = spawn(REPORTS, str(record), into=boundary)
    read(record)
    boundary.kill_all()
    child.wait(timeout=10)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and boundary.members():
        time.sleep(0.02)
    boundary.remove()
    assert not boundary.path.exists()


def test_the_boundary_of_one_invocation_is_not_the_boundary_of_another(
    boundary: Boundary, tmp_path: Path
) -> None:
    support = backend.cgroup_support()
    if not support.available:
        pytest.skip(f"the host has no ownership boundary: {support.reason}")
    other = backend.create_boundary()
    try:
        assert other.path != boundary.path
        record = tmp_path / "child"
        child = spawn(REPORTS, str(record), into=boundary)
        try:
            read(record)
            assert boundary.path.name in read(record)
            assert other.path.name not in read(record)
            assert child.pid in boundary.members()
            assert child.pid not in other.members()
        finally:
            boundary.kill_all()
            child.wait(timeout=10)
    finally:
        other.remove()


#: A parent that starts a child and EXITS, leaving the child behind. The
#: exit of the parent does not end the invocation: the child is still in
#: the boundary, and it is still in it after the parent is gone.
PARENT_EXITS = (
    "import os, subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(p.pid)); "
    "sys.exit(0)"
)

#: A child that makes a process group of its own and reports the group it
#: is in. A group is not a boundary: the group may be new, and the
#: boundary is the same either way.
NEW_GROUP = (
    "import os, sys, time; "
    "os.setpgid(0, 0); "
    "open(sys.argv[1], 'w').write(str(os.getpgid(0))); "
    "open(sys.argv[1] + '.pid', 'w').write(str(os.getpid())); "
    "time.sleep(30)"
)

#: A child that IGNORES SIGTERM: it is the case the escalation is for.
REFUSES_TERM = (
    "import os, signal, sys, time; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "open(sys.argv[1], 'w').write(str(os.getpid())); "
    "time.sleep(30)"
)

#: A child that holds the pipe it inherited, so the reader never reaches
#: EOF while it is alive.
HOLDS_PIPE = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)"


def alive(pid: int) -> bool:
    """Is the process still RUNNING?

    A process that ended and was not reaped is a ZOMBIE: it is still in
    the process table and it still answers a signal, but it is not
    running, and a test that called that "alive" would wait for a corpse.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return raw.rsplit(")", 1)[1].split()[0] != "Z"


def test_the_child_of_a_parent_that_exits_is_still_inside(
    boundary: Boundary, tmp_path: Path
) -> None:
    record = tmp_path / "child"
    parent = spawn(PARENT_EXITS, str(record), into=boundary)
    parent.wait(timeout=10)
    child_pid = int(read(record))
    try:
        assert child_pid in boundary.members()
        assert alive(child_pid)
    finally:
        boundary.kill_all()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and alive(child_pid):
            time.sleep(0.02)
        assert not alive(child_pid)


def test_a_grandchild_is_inside_when_the_parent_and_the_child_are_gone(
    boundary: Boundary, tmp_path: Path
) -> None:
    record = tmp_path / "child"
    parent = spawn(PARENT_EXITS, str(record), into=boundary)
    parent.wait(timeout=10)
    child_pid = int(read(record))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not alive(child_pid):
        time.sleep(0.02)
    try:
        assert child_pid in boundary.members()
    finally:
        boundary.kill_all()


def test_a_process_group_of_its_own_is_still_inside_the_boundary(
    boundary: Boundary, tmp_path: Path
) -> None:
    record = tmp_path / "child"
    child = spawn(NEW_GROUP, str(record), into=boundary)
    try:
        read(record)
        group = int(read(record))
        assert group == child.pid
        assert child.pid in boundary.members()
    finally:
        boundary.kill_all()
        child.wait(timeout=10)


def test_a_descendant_that_refuses_to_end_is_killed_after_the_ask(
    boundary: Boundary, tmp_path: Path
) -> None:
    record = tmp_path / "child"
    child = spawn(REFUSES_TERM, str(record), into=boundary)
    try:
        pid = int(read(record))
        boundary.signal(signal.SIGTERM)
        time.sleep(0.3)
        assert alive(pid)
        assert pid in boundary.members()
        boundary.kill_all()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and alive(pid):
            time.sleep(0.02)
        assert not alive(pid)
    finally:
        boundary.kill_all()
        child.wait(timeout=10)


def test_a_descendant_that_holds_the_pipe_is_inside_the_boundary(
    boundary: Boundary, tmp_path: Path
) -> None:
    record = tmp_path / "child"
    child = spawn(HOLDS_PIPE, str(record), into=boundary)
    try:
        pid = int(read(record))
        assert pid in boundary.members()
    finally:
        boundary.kill_all()
        child.wait(timeout=10)


#: A parent that makes a child that ends at once, and does NOT reap it.
#: The child is a ZOMBIE: it is still in the cgroup, and it is not
#: running, and the kernel does not list it.
MAKES_A_ZOMBIE = (
    "import subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', 'pass']); "
    "open(sys.argv[1], 'w').write(str(p.pid)); "
    "time.sleep(30)"
)


def state_of(pid: int) -> str:
    """The state the kernel reports for this process."""
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]


def test_a_zombie_is_not_a_member_of_the_boundary(boundary: Boundary, tmp_path: Path) -> None:
    """A process that ended and was not reaped is not a member.

    The kernel does not list a zombie in `cgroup.procs`: it holds no
    resources and it is not running, and the boundary is empty of it as
    far as the kernel is concerned. So the list of members is the list of
    the processes that are ALIVE, and the emptiness of the boundary is
    asked of `cgroup.events` instead.
    """
    record = tmp_path / "child"
    maker = spawn(MAKES_A_ZOMBIE, str(record), into=boundary)
    try:
        zombie = int(read(record))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and state_of(zombie) != "Z":
            time.sleep(0.02)
        assert state_of(zombie) == "Z", "the child never became a zombie"
        assert zombie not in boundary.members(), "a zombie was listed as a member"
        assert boundary.members() == (maker.pid,), "the members are not the living ones"
    finally:
        boundary.kill_all()
        maker.wait(timeout=10)


def test_a_boundary_with_only_a_zombie_in_it_is_empty(boundary: Boundary, tmp_path: Path) -> None:
    """A cgroup that holds only a zombie is empty, and can be removed.

    The kernel counts the processes that are alive, so a cgroup whose only
    task is a corpse is not populated - and the boundary can be taken
    away, because there is nothing running in it.
    """
    record = tmp_path / "child"
    maker = spawn(MAKES_A_ZOMBIE, str(record), into=boundary)
    zombie = int(read(record))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and state_of(zombie) != "Z":
        time.sleep(0.02)
    assert state_of(zombie) == "Z"
    os.kill(maker.pid, signal.SIGKILL)
    maker.wait(timeout=10)
    try:
        assert boundary.is_empty(), "a corpse kept the boundary populated"
        boundary.remove()
        assert not boundary.path.exists()
    finally:
        with contextlib.suppress(OSError):
            boundary.remove()


def test_two_boundaries_do_not_see_each_other(tmp_path: Path) -> None:
    support = backend.cgroup_support()
    if not support.available:
        pytest.skip(f"the host has no ownership boundary: {support.reason}")
    first = backend.create_boundary()
    second = backend.create_boundary()
    try:
        one = tmp_path / "one"
        two = tmp_path / "two"
        child_one = spawn(REPORTS, str(one), into=first)
        child_two = spawn(REPORTS, str(two), into=second)
        try:
            read(one)
            read(two)
            assert child_one.pid in first.members()
            assert child_two.pid in second.members()
            assert child_one.pid not in second.members()
            assert child_two.pid not in first.members()
        finally:
            first.kill_all()
            second.kill_all()
            child_one.wait(timeout=10)
            child_two.wait(timeout=10)
    finally:
        for made in (first, second):
            with contextlib.suppress(OSError):
                made.remove()
