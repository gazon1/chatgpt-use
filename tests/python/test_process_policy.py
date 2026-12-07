"""`ProcessPolicy`: how a run is supervised, and which promises it makes.

The policy is the reusable half of a synchronous run (issue #83). Two things
are decided here: the values are immutable and validated, and the two
termination strategies are EXPLICIT - there is no default, because "kill the
process group" and "signal the direct child" are different promises, and a
default hands one of them to a caller that never asked for it.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields

import pytest

from chatgpt_use.adapters.process.supervision import (
    DirectChildOnly,
    OwnedProcessGroup,
    ProcessPolicy,
    StreamMode,
    TerminationStrategy,
)

#: The default strategy of the helper: the group one, with the drain grace
#: chatgpt-use uses today (two seconds).
_GROUP = OwnedProcessGroup(drain_grace=2.0)


def _policy(
    strategy: TerminationStrategy = _GROUP,
    timeout: float | None = 5.0,
    streams: StreamMode = StreamMode.CAPTURED,
    stdout_cap: int | None = None,
    stderr_cap: int | None = None,
) -> ProcessPolicy:
    return ProcessPolicy(
        strategy=strategy,
        timeout=timeout,
        streams=streams,
        stdout_cap=stdout_cap,
        stderr_cap=stderr_cap,
    )


def test_the_strategy_cannot_be_chosen_by_accident() -> None:
    """There is no default strategy: the caller has to name the promise."""
    with pytest.raises(TypeError):
        ProcessPolicy(timeout=5.0, streams=StreamMode.CAPTURED)  # ty: ignore[missing-argument]
    with pytest.raises(ValueError, match="not a termination strategy"):
        _policy(strategy="owned_process_group")  # ty: ignore[invalid-argument-type]


def test_the_two_strategies_are_different_promises() -> None:
    group = OwnedProcessGroup(drain_grace=2.0)
    child = DirectChildOnly()
    assert group != child
    assert group.drain_grace == 2.0
    assert not hasattr(child, "drain_grace")
    assert _policy(strategy=group) != _policy(strategy=child)


def test_the_drain_grace_belongs_to_the_group_strategy() -> None:
    with pytest.raises(ValueError, match="positive number of seconds"):
        OwnedProcessGroup(drain_grace=0)
    with pytest.raises(ValueError, match="positive number of seconds"):
        OwnedProcessGroup(drain_grace=-1.0)
    assert OwnedProcessGroup().drain_grace is None


def test_a_captured_stream_needs_a_drain_grace() -> None:
    """The readers have to be told how long they may wait for an EOF.

    Without the grace, a descendant that holds the pipe open leaves the
    implementation to invent a default: wait for ever, wait not at all, or
    wait for some number nobody chose. The policy refuses instead.
    """
    with pytest.raises(ValueError, match="needs a drain grace"):
        _policy(strategy=OwnedProcessGroup(), streams=StreamMode.CAPTURED)
    with pytest.raises(ValueError, match="needs a drain grace"):
        _policy(strategy=OwnedProcessGroup(), streams=StreamMode.MERGED)
    assert _policy(strategy=OwnedProcessGroup(drain_grace=2.0)).streams is StreamMode.CAPTURED


def test_an_inherited_stream_needs_no_drain_grace() -> None:
    """There are no readers to wait for, so there is no drain to bound."""
    policy = _policy(strategy=OwnedProcessGroup(), streams=StreamMode.INHERITED)
    assert policy.strategy == OwnedProcessGroup()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, False])
def test_a_deadline_that_is_not_a_number_of_seconds_is_refused(value: float) -> None:
    """NaN never fires, an infinity is no deadline, a boolean is not a number."""
    with pytest.raises(ValueError, match="finite positive number of seconds"):
        _policy(timeout=value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, False])
def test_a_drain_grace_that_is_not_a_number_of_seconds_is_refused(value: float) -> None:
    with pytest.raises(ValueError, match="finite positive number of seconds"):
        OwnedProcessGroup(drain_grace=value)


@pytest.mark.parametrize("value", [10**400, -(10**400)])
def test_an_integer_too_large_to_be_a_float_is_refused(value: int) -> None:
    """A bad value is refused, not raised as an overflow from the validator."""
    with pytest.raises(ValueError, match="finite positive number of seconds"):
        _policy(timeout=value)
    with pytest.raises(ValueError, match="finite positive number of seconds"):
        OwnedProcessGroup(drain_grace=value)


def test_a_deadline_is_a_positive_number_of_seconds_or_none() -> None:
    assert _policy(timeout=None).timeout is None
    assert _policy(timeout=0.5).timeout == 0.5
    with pytest.raises(ValueError, match="positive number of seconds"):
        _policy(timeout=0)
    with pytest.raises(ValueError, match="positive number of seconds"):
        _policy(timeout=-1.0)


def test_a_cap_is_a_number_of_bytes_or_none() -> None:
    assert _policy(stdout_cap=None).stdout_cap is None
    assert _policy(stdout_cap=0).stdout_cap == 0
    with pytest.raises(ValueError, match="number of bytes"):
        _policy(stdout_cap=-1)
    with pytest.raises(ValueError, match="number of bytes"):
        _policy(stderr_cap=1.5)  # ty: ignore[invalid-argument-type]


def test_an_inherited_stream_cannot_be_capped() -> None:
    with pytest.raises(ValueError, match="cannot be capped"):
        _policy(streams=StreamMode.INHERITED, stdout_cap=10)
    assert _policy(streams=StreamMode.INHERITED).stdout_cap is None


def test_a_merged_stream_has_one_cap() -> None:
    with pytest.raises(ValueError, match="nowhere to go"):
        _policy(streams=StreamMode.MERGED, stderr_cap=10)
    assert _policy(streams=StreamMode.MERGED, stdout_cap=10).stdout_cap == 10


def test_the_policy_is_immutable() -> None:
    policy = _policy()
    with pytest.raises(FrozenInstanceError):
        policy.timeout = 1.0  # ty: ignore[invalid-assignment]
    with pytest.raises(FrozenInstanceError):
        policy.strategy = DirectChildOnly()  # ty: ignore[invalid-assignment]


def test_the_policy_carries_no_command_and_no_cancel_flag() -> None:
    """A cancel flag belongs to ONE call; a command is not policy."""
    assert {field.name for field in fields(ProcessPolicy)} == {
        "strategy",
        "timeout",
        "streams",
        "stdout_cap",
        "stderr_cap",
    }
