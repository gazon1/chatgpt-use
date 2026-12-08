"""The cgroup v2 ownership boundary: what it keeps, and what it cannot.

Every case here runs a REAL process: the boundary is a promise about the
processes that are inside it, and a mock proves nothing about a process
that calls `setsid()`.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import time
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
def boundary() -> Boundary:
    """A boundary of this invocation, removed when the test is over."""
    support = backend.cgroup_support()
    if not support.available:
        pytest.skip(f"the host has no ownership boundary: {support.reason}")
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


def spawn(code: str, *args: str, into: Boundary | None = None) -> subprocess.Popen[bytes]:
    """Start a child, and put it into the boundary when there is one."""
    kwargs: dict[str, object] = {}
    if into is not None:
        kwargs["preexec_fn"] = backend.placement(into)
    return subprocess.Popen(
        [PYTHON, "-c", code, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )


def read(path: Path) -> str:
    """The contents of a file, once it is there."""
    for _ in range(500):
        try:
            return path.read_text()
        except OSError:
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
        assert made.path.parent != support.root
        assert made.path.name.startswith("process-kit-")
    finally:
        made.remove()


def test_the_probe_of_the_capability_check_leaves_nothing_behind() -> None:
    support = backend.cgroup_support()
    if not support.available:
        pytest.skip(f"the host has no ownership boundary: {support.reason}")
    before = {path.name for path in support.root.glob("process-kit-probe-*")}  # type: ignore[union-attr]
    backend.cgroup_support()
    after = {path.name for path in support.root.glob("process-kit-probe-*")}  # type: ignore[union-attr]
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
    while time.monotonic() < deadline and boundary.members():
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
