"""The platform backend: the mechanism, its limits and its escalation.

Every case here runs a REAL subprocess: what the backend promises is about
signals that reach a process and about the processes that survive them, and
a mock proves neither.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

import process_kit.lifecycle
import process_kit.runner
from process_kit import backend
from process_kit.backend import capabilities
from process_kit.budgets import BUDGETS
from process_kit.command import CommandSpec
from process_kit.result import IncompleteCapture, TimedOut
from process_kit.runner import run, stop_left_running
from process_kit.supervision import DirectChildOnly, OwnedProcessGroup, ProcessPolicy, StreamMode

pytestmark = pytest.mark.os

PYTHON = sys.executable

#: A child that records its pid and TRAPS SIGTERM: it writes the marker and
#: keeps running, so only the escalation can stop it.
TRAPS_TERM = (
    "import os, signal, sys, time; "
    "open(sys.argv[1], 'w').write(str(os.getpid())); "
    "signal.signal(signal.SIGTERM, "
    "lambda *a: open(sys.argv[1] + '.term', 'w').write('term')); "
    "time.sleep(30)"
)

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


def group_policy(timeout: float | None = None) -> ProcessPolicy:
    """The owned-group policy, with the drain grace the readers need."""
    return ProcessPolicy(
        strategy=OwnedProcessGroup(drain_grace=0.5),
        timeout=timeout,
        streams=StreamMode.CAPTURED,
    )


@pytest.fixture
def budgets(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Give the runner the windows a test needs.

    The windows the runner spends are the library's own, and they are not a
    parameter of the public contract - so a test that needs a shorter one
    says so HERE, through the fixture, and the contract stays small.
    """

    def _set(**windows: float) -> None:
        windows_ = dataclasses.replace(BUDGETS, **windows)
        # The windows are read by the lifecycle, and the runner keeps its
        # own reference for the ones it asks about itself.
        monkeypatch.setattr(process_kit.lifecycle, "BUDGETS", windows_)
        monkeypatch.setattr(process_kit.runner, "BUDGETS", windows_)

    return _set


def marker(base: Path, name: str) -> Path:
    """The file a process in the tree writes."""
    return base.with_name(base.name + name)


def spawn_tree(code: str, base: Path, hold: float, mode: str) -> subprocess.Popen[bytes]:
    """Start a leader with a descendant, in a session and a group of its own."""
    return subprocess.Popen(
        [PYTHON, "-c", code, str(base), str(hold), mode], start_new_session=True
    )


def wait_for_pid(base: Path, timeout: float = 5.0) -> int:
    """Wait for the descendant to record its pid, and return it."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if marker(base, ".pid").exists():
            return int(marker(base, ".pid").read_text())
        time.sleep(0.02)
    raise AssertionError("the descendant never started")


def stop_the_tree(proc: subprocess.Popen[bytes]) -> None:
    """Leave nothing of the tree behind, whatever the test did."""
    with contextlib.suppress(OSError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=5)


def test_the_report_names_the_mechanism_each_strategy_uses() -> None:
    group = capabilities(OwnedProcessGroup())
    assert group.mechanism == "posix_process_group"
    assert group.signals_process_group is True

    child = capabilities(DirectChildOnly())
    assert child.mechanism == "direct_child_signal"
    assert child.signals_process_group is False


def test_the_report_says_what_the_mechanism_cannot_do() -> None:
    """A group kill is not a containment mechanism, and the report says so."""
    limits = " ".join(capabilities(OwnedProcessGroup()).limits)
    assert "leaves the group" in limits
    assert "at least one member" in limits

    child_limits = " ".join(capabilities(DirectChildOnly()).limits)
    assert "only the direct child is signalled" in child_limits


def test_the_report_says_what_is_checked_and_what_is_a_precondition() -> None:
    """The report does not promise a check the library cannot make.

    A process that set `SIGCHLD` to `SIG_IGN` is REFUSED before the child
    is started, and the report says so. `SA_NOCLDWAIT` is the same thing
    set from C, and Python cannot see it: it is a PRECONDITION of the
    calling process, and the report says that it is not a checked one -
    the library does not pretend to have refused a host it cannot
    recognise.
    """
    limits = " ".join(capabilities(OwnedProcessGroup()).limits)
    assert "REFUSED" in limits
    assert "SIG_IGN" in limits
    assert "SA_NOCLDWAIT" in limits
    assert "cannot be checked" in limits
    assert "does not pretend to have refused" in limits


def test_the_report_names_the_limit_of_the_listing_only_where_it_is_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report is per READER, and the limit of the listing is the reader's.

    A reader that may TRACE sees every process whatever the mount says: the
    member of another user is not hidden from it. So the limit of the
    listing is not a limit for such a reader - and a report that named it
    anyway would refuse a strategy the host supports, and promise a doubt
    that does not exist.

    So the limit is named when the listing is NOT the whole truth for this
    process, and it is not named when it is.
    """
    monkeypatch.setattr(backend, "inventory_is_complete", lambda: False)
    hidden = " ".join(capabilities(OwnedProcessGroup()).limits)
    assert "hidepid" in hidden, "the limit of a listing that is not whole was not named"

    monkeypatch.setattr(backend, "inventory_is_complete", lambda: True)
    whole = " ".join(capabilities(OwnedProcessGroup()).limits)
    assert "hidepid" not in whole, "a limit that is not there was named"
    assert "not a containment mechanism" in whole, "the report lost the limits it has"


def test_the_report_is_a_value_and_not_a_dictionary() -> None:
    report = capabilities(OwnedProcessGroup())
    assert report.limits
    assert all(isinstance(limit, str) for limit in report.limits)
    assert capabilities(OwnedProcessGroup()) == report


def test_the_owned_group_is_asked_to_end_before_it_is_killed(tmp_path: Path) -> None:
    """The group is asked to end, and the survivors are killed after it.

    The child traps SIGTERM, so it records that it was asked and keeps
    running: only the escalation stops it, and the escalation is bounded.
    """
    pidfile = tmp_path / "pid"
    started = time.monotonic()
    result = run(python(TRAPS_TERM, str(pidfile)), group_policy(timeout=0.3))
    elapsed = time.monotonic() - started

    assert isinstance(result.outcome, TimedOut)
    assert (tmp_path / "pid.term").exists(), "the group was never asked to end"
    pid = int(pidfile.read_text())
    assert wait_gone(pid), "the escalation did not stop the child"
    # The escalation is bounded: the deadline, the grace and a little.
    assert elapsed < 0.3 + 0.5 + 2.0


def test_the_grace_of_zero_is_the_hard_stop(budgets: Callable[..., None], tmp_path: Path) -> None:
    """A grace of zero is the stop the caller asked for: no asking."""
    budgets(terminate_grace=0.0)
    pidfile = tmp_path / "pid"
    result = run(python(TRAPS_TERM, str(pidfile)), group_policy(timeout=0.3))
    assert isinstance(result.outcome, TimedOut)
    assert not (tmp_path / "pid.term").exists(), "the group was asked to end"
    pid = int(pidfile.read_text())
    assert wait_gone(pid), "the child outlived the run that started it"


def test_the_direct_child_strategy_never_signals_a_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The direct child is killed, and nothing else is signalled."""
    signalled: list[tuple[int, int]] = []
    real_kill = os.kill

    def _kill(pid: int, sig: int) -> None:
        signalled.append((pid, sig))
        real_kill(pid, sig)

    def _killpg(pgid: int, sig: int) -> None:
        pytest.fail("the direct-child strategy signalled a process group")

    monkeypatch.setattr(os, "kill", _kill)
    monkeypatch.setattr(os, "killpg", _killpg)
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=0.3, streams=StreamMode.CAPTURED)
    result = run(python("import time; time.sleep(30)"), policy)

    assert isinstance(result.outcome, TimedOut)
    assert signalled, "the child was never signalled"
    assert all(sig == signal.SIGKILL for _pid, sig in signalled), "the child was asked to end"
    # The direct child is the caller's now: the answer came before it was
    # gone, so the caller ends it through the handle.
    if result.left_running is not None:
        stop_left_running(result.left_running)


def test_the_descendant_gets_the_grace_the_leader_ended_early(tmp_path: Path) -> None:
    """The grace is the GROUP's, and the leader's exit does not shorten it.

    The leader ends the moment it is asked, and the descendant is still
    working: it has to be given the whole window, or the grace is a grace
    the descendant never had.
    """
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 0.3, "stay")
    try:
        child = wait_for_pid(base)
        started = time.monotonic()
        backend.stop_group(proc, 1.0)
        elapsed = time.monotonic() - started
    finally:
        stop_the_tree(proc)

    assert marker(base, ".term").exists(), "the group was never asked to end"
    assert marker(base, ".worked").exists(), "the descendant did not get the grace"
    assert elapsed >= 1.0, "the grace ended with the leader"
    assert wait_gone(child), "the descendant outlived the group it belonged to"


def test_the_descendant_that_outlived_the_leader_gets_the_grace(
    budgets: Callable[..., None], tmp_path: Path
) -> None:
    """The leader ended on its own, and the descendant is still working.

    The capture is incomplete - the descendant holds the pipe - and the
    group is settled with the grace the strategy promised: the descendant
    is asked to end and is given the window to do it in.
    """
    budgets(terminate_grace=1.0)
    base = tmp_path / "tree"
    result = run(
        python(LEADER_EXITS, str(base), "0.3", "stay"),
        group_policy(timeout=5.0),
    )
    assert isinstance(result.outcome, IncompleteCapture)
    assert marker(base, ".term").exists(), "the group was never asked to end"
    assert marker(base, ".worked").exists(), "the descendant did not get the grace"
    child = int(marker(base, ".child").read_text())
    assert wait_gone(child), "the descendant outlived the group it belonged to"


def test_the_descendant_that_ends_during_the_grace_is_not_killed(tmp_path: Path) -> None:
    """A descendant that ends in the grace ends on its own.

    It is asked to end, it finishes what it was doing and it goes - and
    the escalation that follows finds nobody to kill.
    """
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 0.3, "exit")
    try:
        child = wait_for_pid(base)
        backend.stop_group(proc, 1.0)
    finally:
        stop_the_tree(proc)

    assert marker(base, ".term").exists(), "the group was never asked to end"
    assert marker(base, ".worked").exists(), "the descendant was killed before it ended"
    assert wait_gone(child), "the descendant outlived the group it belonged to"


def test_the_descendant_that_refuses_to_end_is_killed_after_the_grace(
    tmp_path: Path,
) -> None:
    """A descendant that does not end is killed - and not before the grace.

    It records the SIGTERM and keeps running, so only the escalation stops
    it, and the escalation waits the whole window first.
    """
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        child = wait_for_pid(base)
        started = time.monotonic()
        backend.stop_group(proc, 0.5)
        elapsed = time.monotonic() - started
    finally:
        stop_the_tree(proc)

    assert marker(base, ".term").exists(), "the group was never asked to end"
    assert elapsed >= 0.5, "the descendant was killed before the grace"
    assert wait_gone(child), "the escalation did not stop the descendant"


def test_the_grace_of_zero_asks_nobody(tmp_path: Path) -> None:
    """A grace of zero is the hard stop: the group is never asked."""
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        child = wait_for_pid(base)
        started = time.monotonic()
        backend.stop_group(proc, 0.0)
        elapsed = time.monotonic() - started
    finally:
        stop_the_tree(proc)

    assert not marker(base, ".term").exists(), "the group was asked to end"
    assert elapsed < 0.5, "the hard stop waited for a grace"
    assert wait_gone(child), "the child outlived the group it belonged to"


def test_every_signal_goes_out_while_the_group_is_still_ours(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The grace is a delay, and a delay is where a number is recycled.

    The leader is not reaped between the two signals - it is a zombie, and
    a zombie keeps its number - so the group the escalation kills is still
    the group this invocation owns.
    """
    ours: list[bool] = []
    real_killpg = os.killpg

    def _killpg(pgid: int, sig: int) -> None:
        try:
            os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            ours.append(True)
        except ChildProcessError:
            ours.append(False)
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _killpg)
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        wait_for_pid(base)
        backend.stop_group(proc, 0.5)
        signalled = list(ours)
    finally:
        stop_the_tree(proc)

    # The group is asked to end and then killed, and both signals go out
    # while the leader is still ours.
    assert signalled == [True, True], f"the group was signalled {signalled}"


def test_the_proof_of_the_ownership_is_taken_just_before_the_signal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """THE PROOF AND THE SIGNAL ARE IN THE SAME BREATH.

    The ownership of the group is proved where the signal is sent: the
    question about the leader is asked, and the kill follows it with
    nothing in between - no work, no wait, no other question. The proof
    does not reserve the leader against a reaper of the caller's own, so
    the window it leaves is the window there is - and it is as small as the
    operating system allows.

    The order is the contract, and it is checked here as it happens: every
    signal is preceded by a proof, and nothing stands between the two.
    """
    events: list[str] = []
    real_ask = backend._ask
    real_killpg = os.killpg

    def _ask(proc: subprocess.Popen[Any], options: int) -> object:
        events.append("proof")
        return real_ask(proc, options)

    def _killpg(pgid: int, sig: int) -> None:
        events.append("signal")
        real_killpg(pgid, sig)

    monkeypatch.setattr(backend, "_ask", _ask)
    monkeypatch.setattr(os, "killpg", _killpg)
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        wait_for_pid(base)
        backend.stop_group(proc, 0.5)
        order = list(events)
    finally:
        stop_the_tree(proc)

    signals = [index for index, event in enumerate(order) if event == "signal"]
    assert len(signals) == 2, f"the group was not asked to end and then killed: {order}"
    for index in signals:
        assert index > 0 and order[index - 1] == "proof", (
            f"the signal went out without a proof just before it: {order}"
        )


def test_the_members_of_the_group_are_found_while_they_run(tmp_path: Path) -> None:
    """The group is asked about, and the answer is about what is RUNNING.

    A member that is still working is a member of the group, and the leader
    that is gone is not one: the end of the leader says nothing about the
    members that stayed in it. A member that only waits to be reaped is
    dead, and a dead member is not a survivor.
    """
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        wait_for_pid(base)
        assert backend.group_state(proc) is backend.GroupState.ALIVE, "the member was not found"
        backend.stop_group(proc, 0.0)
        stop = time.monotonic() + 5.0
        while backend.group_state(proc) is backend.GroupState.ALIVE and time.monotonic() < stop:
            time.sleep(0.02)
        assert backend.group_state(proc) is backend.GroupState.EMPTY, "the group was not empty"
    finally:
        stop_the_tree(proc)


def test_the_look_of_the_group_is_a_fresh_snapshot_every_time(tmp_path: Path) -> None:
    """Every look reads `/proc` again, so the answer is the state NOW.

    The look of the group is a SNAPSHOT, and a snapshot that was kept
    would miss a member that forked after it was taken. So every look
    reads the members again: a member that is there is found, and a
    member that is gone - a zombie, which only waits to be reaped - is
    not a member that runs and is not found any more.
    """
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        child = wait_for_pid(base)
        assert backend.group_state(proc) is backend.GroupState.ALIVE, "the member was not found"
        os.kill(child, signal.SIGKILL)
        stop = time.monotonic() + 5.0
        while backend.group_state(proc) is backend.GroupState.ALIVE and time.monotonic() < stop:
            time.sleep(0.02)
        assert backend.group_state(proc) is backend.GroupState.EMPTY, (
            "the member was found after it died"
        )
    finally:
        stop_the_tree(proc)


def test_a_look_that_runs_out_of_time_is_not_a_look_that_found_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """THE WALK IS BOUNDED, and a look that was not finished found nothing.

    The members of the group are found by walking the listing of `/proc`,
    and the walk is work: on a host with a great many processes - or with
    a great many processes coming and going - it is work that can outlast
    the window it belongs to. So the walk is given the deadline of the
    phase, and it stops when the deadline is past.

    A look that ran out of time is NOT a look that found nothing running:
    it is a look that did not finish, and the group is `UNKNOWN` - the
    group is not confirmed empty, and nobody is told that a group nobody
    could look at was stopped.
    """

    class FakeEntry:
        def __init__(self, name: str) -> None:
            self.name = name

    class FakeListing:
        def __enter__(self) -> Iterator[FakeEntry]:
            return iter(FakeEntry(str(number)) for number in range(1000, 4000))

        def __exit__(self, *exc: object) -> bool:
            return False

    class OneEntry:
        def __enter__(self) -> Iterator[FakeEntry]:
            return iter([FakeEntry("1000")])

        def __exit__(self, *exc: object) -> bool:
            return False

    reads: list[str] = []

    slow = [False]

    def slow_read(name: str) -> bytes:
        reads.append(name)
        # The read of the ONE entry of the last listing crosses the
        # deadline: the walk ends AFTER the window it was given.
        time.sleep(0.03 if slow[0] else 0.01)
        # A process of ANOTHER group: the walk goes on, and the deadline is
        # what ends it.
        return f"1 (x) S 1 {4242 + int(name)}".encode()

    monkeypatch.setattr(backend.os, "scandir", lambda path: FakeListing())
    monkeypatch.setattr(backend, "_read_stat", slow_read)
    monkeypatch.setattr(backend, "inventory_is_complete", lambda: True)

    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        wait_for_pid(base)
        # A look with time to spare reads the whole listing and finds a
        # group that holds nothing that runs.
        assert backend.group_state(proc, time.monotonic() + 60.0) is backend.GroupState.EMPTY
        assert len(reads) == 3000, f"the whole listing was not read: {len(reads)}"

        # A look with no time to spare stops, and a look that did not
        # finish is not an empty group.
        reads.clear()
        assert backend.group_state(proc, time.monotonic() + 0.05) is backend.GroupState.UNKNOWN
        assert len(reads) < 300, f"the walk did not stop at the deadline: {len(reads)}"

        # A walk that ENDS LATE is not a walk that found nothing either:
        # the last entry is read after the deadline, and the verdict is
        # taken when the walk is over.
        monkeypatch.setattr(backend.os, "scandir", lambda path: OneEntry())
        slow[0] = True
        reads.clear()
        assert backend.group_state(proc, time.monotonic() + 0.02) is backend.GroupState.UNKNOWN
        assert len(reads) == 1, f"the walk did not finish at the entry: {len(reads)}"
    finally:
        stop_the_tree(proc)


def test_a_stat_that_cannot_be_read_leaves_the_group_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A READ THAT FAILED IS NOT AN ABSENCE.

    The members of the group are found in `/proc`, and an entry this
    process may not read - another user, a host with hidepid - cannot be
    ruled out. So the group is NOT reported as empty: the answer is
    UNKNOWN, and nobody is told that a group nobody could look at was
    stopped.
    """

    def _cannot_read(name: str) -> bytes:
        raise PermissionError(1, "operation not permitted")

    monkeypatch.setattr(backend, "_read_stat", _cannot_read)
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        wait_for_pid(base)
        assert backend.group_state(proc) is backend.GroupState.UNKNOWN, (
            "a group nobody could look at was reported as empty"
        )
    finally:
        stop_the_tree(proc)


def test_a_process_that_went_away_is_not_a_survivor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A process that is NOT THERE is not a member that runs.

    The entry is gone by the time it is read: the process ended, and an
    ended process is not a survivor. That is the one read failure that IS
    an answer - the kernel makes it for us - and the group is empty.
    """

    def _went_away(name: str) -> bytes:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(backend, "_read_stat", _went_away)
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        wait_for_pid(base)
        assert backend.group_state(proc) is backend.GroupState.EMPTY, (
            "a process that went away was reported as a survivor"
        )
    finally:
        stop_the_tree(proc)


def test_a_stat_that_does_not_parse_leaves_the_group_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A line that does not PARSE is a member that cannot be ruled out.

    The group of that process cannot be told, so it cannot be ruled out
    either, and the group is not confirmed empty.
    """
    monkeypatch.setattr(backend, "_read_stat", lambda name: b"this is not a stat line")
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        wait_for_pid(base)
        assert backend.group_state(proc) is backend.GroupState.UNKNOWN, (
            "a line that did not parse was reported as an absent member"
        )
    finally:
        stop_the_tree(proc)


def test_the_hidepid_option_of_the_proc_mount_is_read() -> None:
    """The mount table says whether the listing of `/proc` is the whole truth.

    A host with `hidepid` does not LIST the processes of the other users:
    they are not entries that cannot be read, they are entries that are not
    there at all, and a member of our group that changed its credentials is
    one of them. The option is in the options of the `/proc` mount, and the
    library reads it from there.
    """
    hidden = "36 25 0:32 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw,hidepid=2"
    assert backend._hides_other_users([hidden]) is True
    assert backend._hides_other_users([hidden.replace("hidepid=2", "hidepid=1")]) is True
    assert backend._hides_other_users([hidden.replace("hidepid=2", "hidepid=0")]) is False
    # A mount of something else says nothing about the processes.
    other = "36 25 0:32 / /mnt rw,relatime - tmpfs tmpfs rw,hidepid=2"
    assert backend._hides_other_users([other]) is False
    # And a mount table that says nothing at all hides nothing.
    assert backend._hides_other_users([]) is False
    assert backend._hides_other_users(["this is not a mount table"]) is False


def test_a_mount_table_that_cannot_be_read_does_not_make_the_listing_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A TABLE THAT CANNOT BE READ IS NOT A PROOF OF ANYTHING.

    The library cannot say that the listing of `/proc` is the whole truth
    when it cannot say whether the host hides the other users' processes.
    And the answer it may not give is the answer that says the group is
    empty: so the listing is reported as incomplete, and the group is
    `UNKNOWN`.
    """
    monkeypatch.setattr(backend, "_may_trace", lambda: False)
    monkeypatch.setattr(backend, "_mount_info_lines", lambda: None)
    assert backend.inventory_is_complete() is False


def test_a_reader_that_may_trace_may_look_at_the_other_users(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The KERNEL hides them from a reader that may not trace them.

    A reader that may trace sees the processes of the other users
    whatever `hidepid` says, so the listing is whole for it. The
    privilege of the uid is not the thing that counts: a root inside a
    user namespace may not trace anything outside it.
    """
    hidden = "36 25 0:32 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw,hidepid=2"
    monkeypatch.setattr(backend, "_may_trace", lambda: True)
    monkeypatch.setattr(backend, "_mount_info_lines", lambda: [hidden])
    assert backend.inventory_is_complete() is True

    monkeypatch.setattr(backend, "_may_trace", lambda: False)
    assert backend.inventory_is_complete() is False


def test_the_capability_that_lets_a_reader_see_the_other_users_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The capabilities are read, and a reader that cannot say may not.

    `CAP_SYS_PTRACE` is the capability the kernel asks about when
    `hidepid` is set, and a capability set that cannot be read is not a
    capability: the answer is that the reader may not trace, and the
    listing is asked about instead.
    """
    monkeypatch.setattr(backend, "_effective_capabilities", lambda: 1 << 19)
    assert backend._may_trace() is True

    monkeypatch.setattr(backend, "_effective_capabilities", lambda: 0)
    assert backend._may_trace() is False

    monkeypatch.setattr(backend, "_effective_capabilities", lambda: None)
    assert backend._may_trace() is False


def test_a_capability_of_a_namespace_of_its_own_reaches_nothing_outside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CAPABILITY counts only in the initial user namespace.

    A capability of a process in a user namespace of its own reaches the
    processes of that namespace and not the ones of the host, so a reader
    that holds `CAP_SYS_PTRACE` in a namespace of the caller's own may
    not trace the processes of the other users of the host - and the
    listing is asked about instead.
    """
    monkeypatch.setattr(backend, "_effective_capabilities", lambda: 1 << 19)
    monkeypatch.setattr(backend, "_in_the_initial_user_namespace", lambda: False)
    assert backend._may_trace() is False

    monkeypatch.setattr(backend, "_in_the_initial_user_namespace", lambda: True)
    assert backend._may_trace() is True


def test_the_whole_chain_is_taken_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chain is walked for real, and not one link at a time.

    The answer about the listing is made of several steps: the
    capabilities are read, the capability that lets a reader trace is
    looked for, the namespace is looked at, and the mount table is read.
    A test that replaces a link in the middle proves nothing about the
    chain, so this one replaces only the two reads of the operating
    system and lets the rest of the way be walked.
    """
    hidden = "36 25 0:32 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw,hidepid=2"
    plain = "36 25 0:32 / /proc rw,nosuid,nodev,noexec,relatime - proc proc rw"

    # A reader that may trace, in the initial namespace: the listing is
    # whole for it whatever the mount says.
    monkeypatch.setattr(backend, "_effective_capabilities", lambda: 1 << 19)
    monkeypatch.setattr(backend, "_uid_map_lines", lambda: ["0 0 4294967295"])
    monkeypatch.setattr(backend, "_mount_info_lines", lambda: [hidden])
    assert backend._may_trace() is True
    assert backend.inventory_is_complete() is True

    # The same capability in a namespace of its own reaches nothing
    # outside it, so the mount table is asked instead - and it says that
    # the listing is not the whole truth.
    monkeypatch.setattr(backend, "_uid_map_lines", lambda: ["0 1000 1"])
    assert backend._may_trace() is False
    assert backend.inventory_is_complete() is False

    # A reader without the capability is asked about the mount table too.
    monkeypatch.setattr(backend, "_effective_capabilities", lambda: 0)
    assert backend._may_trace() is False
    assert backend.inventory_is_complete() is False
    monkeypatch.setattr(backend, "_mount_info_lines", lambda: [plain])
    assert backend.inventory_is_complete() is True


def test_the_mapping_of_the_ids_says_which_namespace_this_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The initial namespace maps every id to itself.

    A namespace of the caller's own maps the ids it owns, and the ids it
    owns are not the ids of the host - so a reader in such a namespace
    may not look at the processes of the other users of the host.
    """
    monkeypatch.setattr(backend, "_uid_map_lines", lambda: ["0 0 4294967295"])
    assert backend._in_the_initial_user_namespace() is True

    monkeypatch.setattr(backend, "_uid_map_lines", lambda: ["0 1000 1"])
    assert backend._in_the_initial_user_namespace() is False

    monkeypatch.setattr(backend, "_uid_map_lines", lambda: None)
    assert backend._in_the_initial_user_namespace() is False


def test_a_listing_that_hides_the_other_users_is_not_a_look_that_found_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A LISTING THAT IS NOT THE WHOLE TRUTH IS NOT AN EMPTY GROUP.

    The members of the group are found in `/proc`, and on a host that
    hides the processes of the other users the member that changed its
    credentials is not in the listing at all. The walk finds nothing,
    and the nothing is not a proof: the group is `UNKNOWN`, and nobody is
    told that a group nobody could look at was stopped.
    """
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        child = wait_for_pid(base)
        os.kill(child, signal.SIGKILL)
        stop = time.monotonic() + 5.0
        while backend.group_state(proc) is backend.GroupState.ALIVE and time.monotonic() < stop:
            time.sleep(0.02)
        monkeypatch.setattr(backend, "inventory_is_complete", lambda: False)
        assert backend.group_state(proc) is backend.GroupState.UNKNOWN, (
            "a group nobody could look at was reported as empty"
        )
    finally:
        stop_the_tree(proc)


def test_a_member_that_runs_is_found_even_when_another_entry_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A FACT BEATS THE DOUBT: a member that runs is a member.

    Another entry could not be read, and the group is not confirmed empty
    for that - but a member that WAS found is a fact, and the fact is the
    answer: the group is alive.
    """
    base = tmp_path / "tree"
    proc = spawn_tree(LEADER, base, 30.0, "stay")
    try:
        descendant = wait_for_pid(base)
        real_read = backend._read_stat

        def _only_the_member(name: str) -> bytes:
            if name == str(descendant):
                return real_read(name)
            raise PermissionError(1, "operation not permitted")

        monkeypatch.setattr(backend, "_read_stat", _only_the_member)
        assert backend.group_state(proc) is backend.GroupState.ALIVE, (
            "a member that runs was lost in the doubt about the others"
        )
    finally:
        stop_the_tree(proc)
