"""`RawResult`: the one typed result, and the four words about it.

The vocabulary is a CLOSED set of types, and the four adjectives - complete,
partial, truncated, stopped - have ONE definition each. A consumer that
redefines them re-invents the mistakes this module exists to end.

The combinations the contract does not allow are REFUSED when the result is
built: a result that could not come out of a run is a bug in the caller, and
it is caught where it is made.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
from collections.abc import Callable, Generator
from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from process_kit.result import (
    Cancelled,
    Capped,
    CaptureFailed,
    Exited,
    IncompleteCapture,
    LeftRunning,
    RawResult,
    SpawnFailed,
    SpawnFailureKind,
    TimedOut,
)


def test_a_child_that_exited_is_complete_and_not_stopped() -> None:
    result = RawResult(outcome=Exited(), stdout=b"out", stderr=b"err", returncode=0)
    assert result.complete is True
    assert result.partial is False
    assert result.truncated is False
    assert result.stopped is False


def test_a_non_zero_exit_is_still_an_exit() -> None:
    result = RawResult(outcome=Exited(), returncode=3)
    assert result.returncode == 3
    assert result.complete is True


def test_the_cap_makes_the_output_a_prefix_and_names_the_reason() -> None:
    result = RawResult(outcome=Capped(), stdout=b"0123", returncode=0)
    assert result.truncated is True
    assert result.partial is True
    assert result.complete is False


def test_the_cap_that_stopped_the_child_says_the_run_was_stopped() -> None:
    result = RawResult(outcome=Capped(), stdout=b"0123")
    assert result.returncode is None
    assert result.stopped is True


def test_the_cap_the_child_reached_on_its_own_stopped_nothing() -> None:
    # The child wrote more than the cap and finished a moment later: nobody
    # stopped it, so the run was not stopped.
    result = RawResult(outcome=Capped(), stdout=b"0123", returncode=0)
    assert result.stopped is False


def test_a_held_pipe_is_a_prefix_but_not_a_truncation() -> None:
    result = RawResult(outcome=IncompleteCapture(), stdout=b"half", returncode=0)
    assert result.partial is True
    assert result.truncated is False
    assert result.complete is False
    # The child exited on its own: nobody stopped IT.
    assert result.stopped is False


def test_a_failed_capture_is_a_prefix_and_not_a_truncation() -> None:
    """The pipe failed: the bytes are a prefix, and no limit was reached."""
    result = RawResult(outcome=CaptureFailed(), stdout=b"half")
    assert result.partial is True
    assert result.truncated is False
    assert result.complete is False
    # The child was stopped, because a pipe nobody reads blocks its writer.
    assert result.stopped is True
    assert result.returncode is None


def test_a_failed_capture_of_a_child_that_finished_first_stopped_nothing() -> None:
    """The child had already finished when the pipe failed: nobody stopped it."""
    result = RawResult(outcome=CaptureFailed(), stdout=b"half", returncode=0)
    assert result.stopped is False
    assert result.returncode == 0


def test_a_stopped_run_carries_no_return_code() -> None:
    for outcome in (TimedOut(), Cancelled(), Capped()):
        result = RawResult(outcome=outcome, stdout=b"part")
        assert result.returncode is None
        assert result.partial is True
        assert result.complete is False


def test_a_spawn_failure_has_no_output_and_no_return_code() -> None:
    result = RawResult(
        outcome=SpawnFailed(kind=SpawnFailureKind.MISSING_EXECUTABLE, errno=2, message="nope")
    )
    assert result.returncode is None
    assert result.stdout == b""
    assert result.stderr == b""
    # Nothing was captured, so nothing is a prefix of an answer.
    assert result.partial is False
    assert result.complete is False
    assert result.stopped is False


def test_the_byte_counts_are_the_bytes_kept() -> None:
    result = RawResult(outcome=Exited(), stdout=b"12345", stderr=b"67", returncode=0)
    assert result.stdout_bytes == 5
    assert result.stderr_bytes == 2


def test_the_outcomes_are_distinct_types() -> None:
    outcomes = [
        Exited(),
        TimedOut(),
        Cancelled(),
        Capped(),
        CaptureFailed(),
        IncompleteCapture(),
    ]
    assert len({type(outcome) for outcome in outcomes}) == len(outcomes)


def test_a_result_is_frozen() -> None:
    result = RawResult(outcome=Exited(), returncode=0)
    with pytest.raises(FrozenInstanceError):
        result.stdout = b"other"  # ty: ignore[invalid-assignment]


def test_an_exited_run_without_an_exit_status_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=Exited())


def test_an_incomplete_capture_without_an_exit_status_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=IncompleteCapture(), stdout=b"half")


def test_a_stopped_run_with_an_exit_status_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=TimedOut(), returncode=0)
    with pytest.raises(ValueError):
        RawResult(outcome=Cancelled(), returncode=1)


def test_a_spawn_failure_with_output_or_a_status_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=SpawnFailed(kind=SpawnFailureKind.OTHER), stdout=b"x")
    with pytest.raises(ValueError):
        RawResult(outcome=SpawnFailed(kind=SpawnFailureKind.OTHER), returncode=127)


def test_a_failed_capture_with_an_impossible_status_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=CaptureFailed(), returncode=True)
    with pytest.raises(ValueError):
        RawResult(outcome=CaptureFailed(), returncode="0")  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    "bad",
    [
        lambda: SpawnFailed(kind="missing_executable"),  # ty: ignore[invalid-argument-type]
        lambda: SpawnFailed(kind=None),  # ty: ignore[invalid-argument-type]
        lambda: SpawnFailed(kind=SpawnFailureKind.OTHER, errno=True),
        lambda: SpawnFailed(kind=SpawnFailureKind.OTHER, errno="2"),  # ty: ignore[invalid-argument-type]
        lambda: SpawnFailed(kind=SpawnFailureKind.OTHER, message=5),  # ty: ignore[invalid-argument-type]
    ],
)
def test_a_spawn_failure_that_could_not_happen_is_refused(bad: Callable[[], SpawnFailed]) -> None:
    """The kind, the errno and the message are the facts, and they are checked."""
    with pytest.raises(ValueError):
        bad()


def test_output_that_is_not_bytes_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=Exited(), stdout="text", returncode=0)  # ty: ignore[invalid-argument-type]


def test_an_outcome_outside_the_closed_set_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome="exited", returncode=0)  # ty: ignore[invalid-argument-type]


def test_a_boolean_is_not_an_exit_status() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=Exited(), returncode=True)


@contextlib.contextmanager
def _child() -> Generator[subprocess.Popen[Any]]:
    """A real child process, to be the thing a handle holds."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def test_a_child_that_refused_the_signal_is_handed_back() -> None:
    """The child is still running, so nothing was stopped."""
    with _child() as proc:
        result = RawResult(outcome=TimedOut(), left_running=LeftRunning(_process=proc))
        assert result.left_running is not None
        assert result.left_running.pid == proc.pid
        # The handle is CLOSED: the process and the ownership of the group
        # are not handed out, so a consumer cannot take the ownership away
        # from the library and disagree with it about what the invocation
        # owns.
        assert not hasattr(result.left_running, "process")
        assert not hasattr(result.left_running, "owns_group")
        # The runner tried to stop it and the child is still there: saying
        # the run was stopped would be a promise the runner cannot keep.
        assert result.stopped is False
        assert result.partial is True


def test_a_finished_run_may_not_carry_a_running_child() -> None:
    """A child that chose its exit status is not running."""
    with _child() as proc:
        with pytest.raises(ValueError):
            RawResult(outcome=Exited(), returncode=0, left_running=LeftRunning(_process=proc))
        with pytest.raises(ValueError):
            RawResult(
                outcome=IncompleteCapture(), returncode=0, left_running=LeftRunning(_process=proc)
            )
        with pytest.raises(ValueError):
            RawResult(
                outcome=SpawnFailed(kind=SpawnFailureKind.OTHER),
                left_running=LeftRunning(_process=proc),
            )


def test_a_run_with_an_exit_status_may_not_carry_a_running_child() -> None:
    with _child() as proc, pytest.raises(ValueError):
        RawResult(outcome=Capped(), returncode=0, left_running=LeftRunning(_process=proc))


def test_a_hand_back_that_is_not_a_hand_back_is_refused() -> None:
    with pytest.raises(ValueError):
        RawResult(outcome=TimedOut(), left_running="4321")  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize(
    "bad",
    [
        lambda: LeftRunning(_process="4321"),  # ty: ignore[invalid-argument-type]
        lambda: LeftRunning(_process=4321),  # ty: ignore[invalid-argument-type]
        lambda: LeftRunning(_process=None),  # ty: ignore[invalid-argument-type]
    ],
)
def test_a_handle_that_does_not_hold_a_process_is_refused(bad: Callable[[], LeftRunning]) -> None:
    """A handle that names a process with a NUMBER cannot be one."""
    with pytest.raises(ValueError):
        bad()


def test_a_handle_that_could_not_say_who_owns_the_group_is_refused() -> None:
    with _child() as proc, pytest.raises(ValueError):
        LeftRunning(_process=proc, _owns_group="yes")  # ty: ignore[invalid-argument-type]
