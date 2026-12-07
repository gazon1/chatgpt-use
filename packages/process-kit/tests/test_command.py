"""`CommandSpec`: the identity of a command, and nothing else.

The value is the shared, neutral half of a synchronous run (issue #82): what
the command IS. Everything it must not carry - a deadline, a cancel flag, an
output cap, a termination strategy - has its own place, and a test here says
so, because a value that grows a policy field later is how a reusable policy
becomes a stale one.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError, fields
from pathlib import Path

import pytest

from process_kit.command import CommandSpec


def test_the_executable_must_be_a_non_empty_string() -> None:
    with pytest.raises(ValueError, match="non-empty string"):
        CommandSpec("")
    with pytest.raises(ValueError, match="non-empty string"):
        CommandSpec(None)  # ty: ignore[invalid-argument-type]


def test_an_argument_must_be_a_string() -> None:
    with pytest.raises(ValueError, match="not a string"):
        CommandSpec("echo", [1])  # ty: ignore[invalid-argument-type]


def test_one_string_is_not_a_sequence_of_arguments() -> None:
    """A string passed as the arguments would become one argument per character."""
    with pytest.raises(ValueError, match="not one string"):
        CommandSpec("echo", "hello")


def test_an_unordered_collection_is_not_a_sequence_of_arguments() -> None:
    """A set has no order, so it is not a command line.

    The order of the arguments IS the command line, so a collection that
    has none is refused instead of being flattened into whatever order
    it happened to yield today.
    """
    with pytest.raises(ValueError, match="ordered sequence"):
        CommandSpec("echo", {"a", "b"})
    with pytest.raises(ValueError, match="ordered sequence"):
        CommandSpec("echo", {"a": 1})


def test_an_unordered_collection_is_not_a_sequence_of_descriptors() -> None:
    """The same rule for the descriptors."""
    with pytest.raises(ValueError, match="ordered sequence"):
        CommandSpec("rg", pass_fds={3, 4})
    with pytest.raises(ValueError, match="ordered sequence"):
        CommandSpec("rg", pass_fds={3: 4})


def test_the_argv_boundaries_survive_verbatim() -> None:
    """A space, a quote and a metacharacter are DATA, not syntax."""
    spec = CommandSpec("echo", ["a b", "'quoted'", "$(id)", ";rm -rf /"])
    assert spec.argv == ("echo", "a b", "'quoted'", "$(id)", ";rm -rf /")
    assert spec.args == ("a b", "'quoted'", "$(id)", ";rm -rf /")


def test_the_working_directory_is_kept() -> None:
    assert CommandSpec("git", cwd=Path("/repo")).cwd == Path("/repo")
    assert CommandSpec("git", cwd="/repo").cwd == Path("/repo")
    assert CommandSpec("git").cwd is None


def test_the_working_directory_holds_no_nul() -> None:
    """A path with a NUL in it cannot be passed to a child at all."""
    with pytest.raises(ValueError, match="holds a NUL"):
        CommandSpec("git", cwd=Path("/repo\0"))
    with pytest.raises(ValueError, match="holds a NUL"):
        CommandSpec("git", cwd="/repo\0")


def test_the_descriptors_passed_to_the_child_are_kept() -> None:
    assert CommandSpec("rg", pass_fds=[7, 9]).pass_fds == (7, 9)
    with pytest.raises(ValueError, match="non-negative integer"):
        CommandSpec("rg", pass_fds=[-1])


@pytest.mark.parametrize("value", [b"\x03", bytearray(b"\x03"), memoryview(b"\x03"), "7"])
def test_the_descriptors_are_not_text_or_bytes(value: object) -> None:
    """Text and buffers would be iterated number by number, one descriptor each."""
    with pytest.raises(ValueError, match="not text or bytes"):
        CommandSpec("rg", pass_fds=value)  # ty: ignore[invalid-argument-type]


def test_the_descriptors_may_be_a_plain_sequence_of_numbers() -> None:
    """The ordinary case is still allowed: a sequence of descriptor numbers."""
    assert CommandSpec("rg", pass_fds=[7, 9]).pass_fds == (7, 9)
    assert CommandSpec("rg", pass_fds=(7,)).pass_fds == (7,)
    assert CommandSpec("rg", pass_fds=range(2)).pass_fds == (0, 1)


def test_the_descriptors_must_be_a_sequence() -> None:
    """A value that cannot be iterated is refused like any other bad value."""
    with pytest.raises(ValueError, match="sequence of numbers"):
        CommandSpec("rg", pass_fds=None)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="sequence of numbers"):
        CommandSpec("rg", pass_fds=7)  # ty: ignore[invalid-argument-type]


def test_the_arguments_must_be_a_sequence() -> None:
    """The same contract for the arguments: a ValueError, not a TypeError."""
    with pytest.raises(ValueError, match="sequence of strings"):
        CommandSpec("echo", 42)  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="sequence of strings"):
        CommandSpec("echo", None)  # ty: ignore[invalid-argument-type]


def test_the_collections_the_value_holds_are_tuples() -> None:
    """A consumer of the value never has to ask what shape it got."""
    spec = CommandSpec("rg", ["--files"], pass_fds=[7])
    assert isinstance(spec.args, tuple)
    assert isinstance(spec.pass_fds, tuple)
    assert spec.argv == ("rg", "--files")


def test_an_inherited_environment_is_not_an_empty_one() -> None:
    """`None` inherits, `{}` is empty on purpose. They are different commands."""
    inherited = CommandSpec("env")
    empty = CommandSpec("env", env={})
    explicit = CommandSpec("env", env={"PATH": "/usr/bin"})
    assert inherited.env is None
    assert inherited.inherits_env is True
    assert empty.env == {}
    assert empty.inherits_env is False
    assert explicit.env == {"PATH": "/usr/bin"}
    assert inherited != empty


def test_the_environment_is_copied_and_frozen() -> None:
    """A caller that keeps its dict cannot change the command afterwards."""
    env = {"PATH": "/usr/bin"}
    spec = CommandSpec("env", env=env)
    env["PATH"] = "/evil"
    env["EXTRA"] = "1"
    assert spec.env == {"PATH": "/usr/bin"}
    with pytest.raises(TypeError):
        spec.env["PATH"] = "/evil"  # ty: ignore[invalid-assignment]


def test_the_environment_names_and_values_are_checked() -> None:
    with pytest.raises(ValueError, match="non-empty string"):
        CommandSpec("env", env={"": "x"})
    with pytest.raises(ValueError, match="valid environment name"):
        CommandSpec("env", env={"A=B": "x"})
    with pytest.raises(ValueError, match="not a string"):
        CommandSpec("env", env={"A": 1})  # ty: ignore[invalid-argument-type]


def test_the_command_is_immutable() -> None:
    spec = CommandSpec("echo", ["hi"])
    with pytest.raises(FrozenInstanceError):
        spec.executable = "other"  # ty: ignore[invalid-assignment]
    with pytest.raises(FrozenInstanceError):
        spec.args = ("other",)  # ty: ignore[invalid-assignment]


def test_equal_commands_hash_equal() -> None:
    one = CommandSpec("echo", ["hi"], env={"A": "B"})
    other = CommandSpec("echo", ["hi"], env={"A": "B"})
    assert one == other
    assert hash(one) == hash(other)


def test_the_spec_carries_no_policy() -> None:
    """A deadline, a cancel flag, a cap or a strategy are NOT command identity."""
    assert {field.name for field in fields(CommandSpec)} == {
        "executable",
        "args",
        "cwd",
        "env",
        "pass_fds",
    }
