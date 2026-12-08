"""The windows the runner spends, and the bound they add up to.

The windows are the library's own, and they live in ONE place. The bound
they add up to is what a caller may rely on: the cleanup of a run cannot
take longer than the sum of the windows, and a test proves it on a real
child that refuses to end.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from process_kit.budgets import BUDGETS, Budgets
from process_kit.command import CommandSpec
from process_kit.result import TimedOut
from process_kit.runner import run
from process_kit.supervision import OwnedProcessGroup, ProcessPolicy, StreamMode

pytestmark = pytest.mark.os

#: A child that IGNORES SIGTERM: only the escalation stops it, and the
#: escalation spends the whole termination window.
IGNORES_TERM = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)"


def test_every_window_must_be_a_number_of_seconds() -> None:
    for bad in (-1.0, float("nan"), float("inf"), True, "1"):
        with pytest.raises(ValueError):
            Budgets(terminate_grace=bad)  # ty: ignore[invalid-argument-type]


def test_a_window_of_zero_is_allowed() -> None:
    """A window of zero is a promise: the hard stop, and no waiting."""
    assert Budgets(terminate_grace=0.0).terminate_grace == 0.0


def test_the_bound_is_the_sum_of_the_windows() -> None:
    budgets = Budgets(terminate_grace=0.5, reap=1.0, tail=0.2, settle=2.0)
    assert budgets.cleanup_upper_bound() == pytest.approx(3.7)


def test_the_callers_drain_grace_is_inside_the_bound() -> None:
    """The caller's own window is added to the bound, not hidden by it."""
    budgets = Budgets()
    assert budgets.cleanup_upper_bound(10.0) == pytest.approx(
        budgets.terminate_grace + budgets.reap + budgets.tail + 10.0
    )


def test_the_documented_bound_is_the_bound() -> None:
    """The README says how long the cleanup may take, and it is true.

    A caller asks "how long can a run take after its deadline", and the
    README answers with a number. A number that drifts from the code is a
    lie told to a caller, so the two are checked against each other here.
    """
    readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
    assert f"{BUDGETS.cleanup_upper_bound():g} seconds" in readme


def test_the_cleanup_of_a_hostile_run_stays_inside_the_bound() -> None:
    """A child that ignores SIGTERM does not stretch the cleanup.

    The deadline ends the waiting, and the cleanup spends the windows it
    has - the termination window, the reap window, the tail window and the
    drain window - and not one moment more.
    """
    timeout = 0.2
    policy = ProcessPolicy(
        strategy=OwnedProcessGroup(drain_grace=0.5),
        timeout=timeout,
        streams=StreamMode.CAPTURED,
    )
    started = time.monotonic()
    result = run(CommandSpec(sys.executable, ("-c", IGNORES_TERM)), policy)
    elapsed = time.monotonic() - started

    assert isinstance(result.outcome, TimedOut)
    bound = BUDGETS.cleanup_upper_bound(0.5)
    assert elapsed - timeout <= bound, f"the cleanup took {elapsed - timeout:.2f}s"


def test_a_killed_supervisor_leaves_nothing_to_clean_up_later(tmp_path: Path) -> None:
    """A supervisor that is killed leaves no litter behind.

    The invocation's footprint is a PROCESS GROUP and nothing else: there
    is no directory, no file and no lock that a later run has to guess
    about, and a supervisor that dies cannot leave an empty one behind.

    What it does leave is the child it started - that is what a supervisor
    crash means - and the child is in a group of its own, so nobody else's
    group is touched by it, and the group that is left can still be stopped
    by the group it leads.
    """
    helper = tmp_path / "supervisor.py"
    helper.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "from process_kit import CommandSpec, OwnedProcessGroup, ProcessPolicy, StreamMode\n"
        "from process_kit.runner import run\n"
        "run(CommandSpec(sys.executable, ('-c', 'import time; time.sleep(30)')),\n"
        "    ProcessPolicy(strategy=OwnedProcessGroup(drain_grace=0.5), timeout=30.0,\n"
        "        streams=StreamMode.CAPTURED))\n"
    )
    proc = subprocess.Popen([sys.executable, str(helper)], start_new_session=True)
    try:
        child = _wait_for_a_child(proc.pid)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5.0)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    # The child outlived the supervisor, and it is in a group of its own:
    # the group id is the child's own pid, not the supervisor's.
    assert _alive(child), "the child did not outlive the supervisor"
    assert os.getpgid(child) == child, "the child is in somebody else's group"
    # Nothing else is left: the invocation wrote no file and made no
    # directory, so there is nothing for a later run to clean up.
    assert [entry for entry in tmp_path.iterdir() if entry.name != helper.name] == []
    # And the group that is left can still be stopped: it is the child's own.
    os.killpg(child, signal.SIGKILL)
    assert _wait_gone(child), "the group outlived the stop"


def _wait_for_a_child(supervisor: int) -> int:
    """The pid of the child the supervisor started, once it is there."""
    stop = time.monotonic() + 5.0
    while time.monotonic() < stop:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            _, _, rest = stat.rpartition(")")
            fields = rest.split()
            # After the closing bracket the fields are: state, ppid, pgrp, session.
            if len(fields) > 1 and int(fields[1]) == supervisor:
                return int(entry.name)
        time.sleep(0.02)
    raise AssertionError("the supervisor did not start a child")


def _alive(pid: int) -> bool:
    """Is the process with this number still running?"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    """Wait for the process with this number to be gone."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if not _alive(pid):
            return True
        time.sleep(0.02)
    return False
