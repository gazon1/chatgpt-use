"""The ownership of a child: what the handle holds, and what it may do.

The handle is the library's OWNERSHIP of what it could not stop, and the
caller may ask it more than once. So the states of the handle are named,
and the transitions between them are checked here - on REAL processes,
because what is being checked is what the operating system does.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, cast

import pytest

import process_kit.backend
import process_kit.capture
import process_kit.lifecycle
from process_kit.budgets import BUDGETS
from process_kit.command import CommandSpec
from process_kit.result import HandleState, TimedOut
from process_kit.runner import left_running_of, run, stop_left_running
from process_kit.supervision import OwnedProcessGroup, ProcessPolicy, StreamMode

pytestmark = pytest.mark.os

PYTHON = sys.executable

#: The real `os.killpg`, kept before anything patches it.
REAL_OS_KILLPG = os.killpg

#: A leader that ends on its own and leaves a descendant behind: the leader
#: is gone, and the group is what is left.
LEAVES_AND_EXITS = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(p.pid)); sys.stdout.flush()"
)

#: A leader that IGNORES the SIGTERM and leaves a descendant that ignores
#: it too: nothing in the tree ends by itself, and only the escalation can
#: stop it.
LEADER_AND_DESCENDANT_IGNORE_TERM = (
    "import signal, subprocess, sys, time; "
    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "p = subprocess.Popen([sys.executable, '-c', "
    "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(p.pid)); sys.stdout.flush(); "
    "time.sleep(30)"
)


def python(code: str, *args: str) -> CommandSpec:
    """A command that runs `code` in this interpreter."""
    return CommandSpec(PYTHON, ("-c", code, *args))


def group_policy(timeout: float | None = None) -> ProcessPolicy:
    """The owned-group policy, with the drain grace the readers need."""
    return ProcessPolicy(
        strategy=OwnedProcessGroup(drain_grace=0.5),
        timeout=timeout,
        streams=StreamMode.CAPTURED,
    )


def alive(pid: int) -> bool:
    """Is the pid still in the process table?"""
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


def _refuse_the_group(pgid: int, sig: int) -> None:
    """The group kill the operating system refuses."""
    raise PermissionError(1, "operation not permitted")


def test_the_handle_walks_through_its_states(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The handle is asked more than once, and it says what it holds NOW.

    The leader ended on its own and the descendant is still in the group,
    so the handle stands for the GROUP. The group cannot be signalled, so
    the stop does not take and the handle is KEPT - the caller may try
    again. The second attempt reaches the group, the leader is reaped, and
    the handle is an IDEMPOTENT SUCCESS from then on.
    """
    pidfile = tmp_path / "descendant.pid"
    monkeypatch.setattr(os, "killpg", _refuse_the_group)
    result = run(python(LEAVES_AND_EXITS, str(pidfile)), group_policy(timeout=5.0))
    descendant = int(pidfile.read_text())
    handle = result.left_running
    assert handle is not None, "the group that outlived the run was lost"
    # The leader ENDED: the group is what is left.
    assert handle._state is HandleState.GROUP
    assert handle.stands_for_group
    # The group is still there, so the stop does not take and the handle is
    # KEPT - the caller still owns what the run could not stop.
    assert stop_left_running(handle) is False
    assert handle._state is HandleState.GROUP
    assert alive(descendant), "a refused signal stopped the descendant"
    # The caller stops the group for real: the handle says so, and the
    # descendant dies with it.
    monkeypatch.undo()
    assert stop_left_running(handle) is True
    assert handle._state is HandleState.REAPED
    assert wait_gone(descendant)
    # And asking again changes nothing: the handle the library reaped is an
    # idempotent success.
    assert stop_left_running(handle) is True


def test_a_lost_ownership_is_never_signalled_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A number that may be somebody else's is not reached for.

    A reaper of the caller's own takes the status of the library's child.
    The ownership of the number is LOST with it - the group it led may be
    another group's by now - so the group is never signalled, and the
    answer to a stop is the truth: the library cannot prove that anything
    of the invocation is gone.
    """
    real_waitid = os.waitid
    real_waitpid = os.waitpid
    signalled: list[int] = []
    stolen = False

    def _waitid(idtype: int, pid: int, options: int) -> Any:
        nonlocal stolen
        info = real_waitid(idtype, pid, options)
        if info is not None and not stolen:
            # Somebody else takes the status the moment the leader is gone.
            stolen = True
            real_waitpid(pid, 0)
        return info

    def _killpg(pgid: int, sig: int) -> None:
        signalled.append(pgid)
        REAL_OS_KILLPG(pgid, sig)

    monkeypatch.setattr(os, "waitid", _waitid)
    monkeypatch.setattr(os, "killpg", _killpg)
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert stolen, "the status was not taken by anybody"
    handle = result.left_running
    assert handle is not None, "the handle was lost behind the run"
    # The ownership is LOST: the handle says so, and it is not the group.
    assert handle._state is HandleState.LOST_GROUP
    assert handle.stands_for_group
    # The group is not reached for: the number may be somebody else's now.
    before = len(signalled)
    assert stop_left_running(handle) is False
    assert len(signalled) == before, "the group was signalled without a proven ownership"


def test_a_question_that_failed_is_not_a_lost_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A QUESTION THAT FAILED is not an answer, and not a lost ownership.

    The operating system could not be asked about the leader, so the
    library cannot say whether it runs and cannot say that it is gone. The
    ownership of the number is UNPROVEN rather than lost, and the two are
    different facts: a handle frozen as lost on a question that failed
    would take away a chance that is still there.

    So nothing is signalled on a guess - and the handle may be asked again,
    and the question may be answered then.
    """

    def _broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the question cannot be answered")

    monkeypatch.setattr(os, "waitid", _broken)
    with pytest.raises(OSError) as failure:
        run(python("import time; time.sleep(30)"), group_policy(timeout=1.0))
    handle = left_running_of(failure.value)
    assert handle is not None, "the child was lost behind the error"
    # The ownership is UNPROVEN, and the handle says that.
    assert handle._state is HandleState.UNPROVEN
    assert handle.stands_for_group
    # Nothing was signalled on a guess: the question may be answered later.
    monkeypatch.undo()
    assert stop_left_running(handle) is True
    assert wait_gone(handle.pid)


def test_two_threads_that_stop_the_same_handle_do_not_both_signal_the_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The handle is stopped by ONE THREAD AT A TIME.

    Two threads stop the same handle at the same moment. The stop is
    serialized by the lock the handle carries, so the second thread finds
    the state the first one left - the group is stopped and the leader is
    reaped - and it does NOT signal the group a second time. That matters:
    the reaping FREES the number the group is identified by, and a second
    signal could reach a group that is somebody else's by now.

    One stop signals the group more than once - the hard stop that goes
    out between the two looks at it - so the test does not count the
    signals: it reads which THREAD made them, and the answer is one: the
    two stops did not interleave.
    """
    pidfile = tmp_path / "descendant.pid"
    # The group's kill is REFUSED while the run goes on, so the group
    # outlives the run and the handle stands for it.
    monkeypatch.setattr(os, "killpg", _refuse_the_group)
    result = run(python(LEAVES_AND_EXITS, str(pidfile)), group_policy(timeout=5.0))
    handle = result.left_running
    assert handle is not None, "the group that outlived the run was lost"
    assert handle._state is HandleState.GROUP
    signalled: list[tuple[int, int]] = []

    def _record(pgid: int, sig: int) -> None:
        signalled.append((threading.get_ident(), sig))
        # The signal is slow on purpose: the second thread would find the
        # group still there if the two stops were not serialized.
        time.sleep(0.05)
        REAL_OS_KILLPG(pgid, sig)

    monkeypatch.setattr(os, "killpg", _record)
    answers: list[bool] = []

    def _stop() -> None:
        answers.append(stop_left_running(handle))

    threads = [threading.Thread(target=_stop) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert answers == [True, True], f"the two stops answered {answers}"
    assert signalled, "the group was never signalled"
    threads_that_signalled = {who for who, _ in signalled}
    assert len(threads_that_signalled) == 1, (
        f"the two stops interleaved: {len(threads_that_signalled)} threads signalled the group"
    )
    assert handle._state is HandleState.REAPED


def test_a_group_that_cannot_be_looked_at_is_not_a_stopped_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A group nobody could look at is not a group that was stopped.

    The members of the group are found in `/proc`, and an entry this
    process may not read cannot be ruled out. So the group is not
    confirmed empty: the run does not say that the cleanup finished, and
    the handle comes back to the caller.
    """
    pidfile = tmp_path / "descendant.pid"

    def _cannot_read(name: str) -> bytes:
        raise PermissionError(1, "operation not permitted")

    monkeypatch.setattr(process_kit.backend, "_read_stat", _cannot_read)
    result = run(python(LEAVES_AND_EXITS, str(pidfile)), group_policy(timeout=5.0))
    assert result.left_running is not None, "a group nobody could look at was left alone"
    assert result.stopped is False, "a group nobody could look at was reported as stopped"
    assert result.left_running.stands_for_group


def test_an_error_while_the_leader_is_reaped_leaves_the_handle_usable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failure BETWEEN the two steps does not lose what the handle holds.

    The group is stopped, the leader is gone, and the reaping of the leader
    is what failed. The handle is not REAPED then - the library does not
    know that it reaped anything - so the handle keeps what it holds, and
    the caller may ask again: the stop that already happened is not undone
    by asking again.
    """
    pidfile = tmp_path / "descendant.pid"
    monkeypatch.setattr(os, "killpg", _refuse_the_group)
    result = run(python(LEAVES_AND_EXITS, str(pidfile)), group_policy(timeout=5.0))
    handle = result.left_running
    assert handle is not None
    assert stop_left_running(handle) is False
    assert handle._state is HandleState.GROUP
    # The group is stopped for real now, and the reaping of the leader
    # fails: the error travels, and the handle keeps what it holds.
    monkeypatch.undo()

    def _the_reap_fails(proc: Any) -> None:
        raise OSError("the leader could not be reaped")

    monkeypatch.setattr(process_kit.lifecycle, "reap_leader", _the_reap_fails)
    with pytest.raises(OSError):
        stop_left_running(handle)
    assert handle._state is HandleState.GROUP, "the handle forgot what it holds"
    # And the caller may ask again: the group is already stopped, and the
    # leader is reaped this time.
    monkeypatch.undo()
    assert stop_left_running(handle) is True
    assert handle._state is HandleState.REAPED


def test_the_cleanup_of_a_tree_that_survives_the_leader_stays_inside_the_bound(
    tmp_path: Path,
) -> None:
    """The bound holds for the tree that is the hardest to stop.

    The leader ignores the SIGTERM, and the descendant ignores it too -
    so nothing in the tree ends by itself, and the cleanup has to escalate
    and then collect what it can. The deadline ends the waiting, and the
    cleanup spends the windows it has and not one moment more.
    """
    pidfile = tmp_path / "descendant.pid"
    timeout = 0.2
    started = time.monotonic()
    result = run(
        python(LEADER_AND_DESCENDANT_IGNORE_TERM, str(pidfile)),
        group_policy(timeout=timeout),
    )
    elapsed = time.monotonic() - started
    assert isinstance(result.outcome, TimedOut)
    bound = BUDGETS.cleanup_upper_bound(0.5)
    assert elapsed - timeout <= bound, f"the cleanup took {elapsed - timeout:.2f}s"
    # The descendant was stopped with the group: the run does not leave a
    # member of its own group behind.
    descendant = int(pidfile.read_text())
    assert wait_gone(descendant), "the descendant outlived the run"


def test_a_descriptor_that_will_not_close_does_not_take_the_answer_away() -> None:
    """A close that FAILS is a leak of one descriptor, and not a lost run.

    The pipes are closed on the way out, and a descriptor that refuses to
    close cannot be forced. So the refusal is swallowed: the answer the
    caller gets is the answer the run produced, and a failure that cannot
    be fixed is not dressed up as one.
    """

    class Refuses:
        def close(self) -> None:
            raise OSError("the descriptor would not close")

    class Process:
        stdin = Refuses()
        stdout = None
        stderr = None

    process_kit.capture.close_streams(cast("subprocess.Popen[Any]", Process()))
