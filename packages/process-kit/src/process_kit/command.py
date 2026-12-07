"""The identity of a synchronous child process.

Neutral by construction: this module says what a command IS, and nothing
about how it is supervised, what it is allowed to read, or what its output
means. Those are policy (`supervision.py`) and results (#84), and they live
in their own modules so this one can be lifted into the shared process
library unchanged (#86).

Four facts make up a command's identity:

- the executable and its arguments, as ARGV - the boundaries between them
  are data, and never a shell's business;
- the working directory;
- the environment, which has THREE states and not two: inherited (`None`),
  intentionally empty (`{}`) and explicit;
- the descriptors passed to the child.

Everything else a caller can name - a deadline, a cancel flag, an output cap,
a termination strategy - is policy or per-invocation control, and it is
deliberately NOT here: a value that carries a deadline in it cannot be reused
for a call with a different one, and one that carries a cancel flag would
stop the wrong command when it was reused.

There is no shell here: no `shell=True`, no parser, no interpolation. The
only caller that turns text into `sh -c` is chatgpt-use's own permission-gated
shell facade (#85), and it does that in the consumer, not here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

__all__ = ["CommandSpec"]


@dataclass(frozen=True, slots=True, init=False)
class CommandSpec:
    """An immutable description of the command to run.

    The value is deeply immutable: the collections are copied on the way in,
    so a caller that keeps a reference to the list it passed cannot change
    the command afterwards, and the environment the value holds cannot be
    edited at all. What the value HOLDS is normalized on the way in - the
    arguments are a tuple, the working directory a Path, the environment a
    frozen mapping - so two specs that say the same thing are the same value.

    The constructor takes any ORDERED iterable for the arguments and
    the descriptors - a list, a tuple, a generator - and refuses an
    unordered one: a set has no order, so the arguments it holds are not
    a command line, and a mapping is a table and not a list of arguments.
    The ATTRIBUTES are always tuples, so a consumer of the value never
    has to ask what it got.
    """

    executable: str
    args: tuple[str, ...] = ()
    cwd: Path | None = None
    env: Mapping[str, str] | None = None
    pass_fds: tuple[int, ...] = ()

    def __init__(
        self,
        executable: str,
        args: Iterable[str] = (),
        cwd: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        pass_fds: Iterable[int] = (),
    ) -> None:
        set_field = object.__setattr__
        set_field(self, "executable", _executable(executable))
        set_field(self, "args", _args(args))
        set_field(self, "cwd", _cwd(cwd))
        set_field(self, "env", _env(env))
        set_field(self, "pass_fds", _fds(pass_fds))

    @property
    def argv(self) -> tuple[str, ...]:
        """The whole command line, as ARGV.

        The executable and the arguments are separate strings all the way to
        `execve`: an argument that contains a space, a quote or a shell
        metacharacter is ONE argument, and stays one.
        """
        return (self.executable, *self.args)

    @property
    def inherits_env(self) -> bool:
        """Does the child inherit this process's environment?

        `False` for an explicitly empty environment too: an empty
        environment is a choice, and inheriting is another one. They are not
        the same thing, and the library never collapses them.
        """
        return self.env is None

    def __hash__(self) -> int:
        # The default hash of a frozen dataclass hashes the fields, and the
        # environment is a mapping - which is not hashable. The command is a
        # value, so it hashes by what it says.
        env = None if self.env is None else tuple(sorted(self.env.items()))
        return hash((self.executable, self.args, self.cwd, env, self.pass_fds))


def _executable(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("the executable must be a non-empty string")
    if "\0" in value:
        raise ValueError("the executable holds a NUL")
    return value


def _args(value: Iterable[str]) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)):
        # A string here would be iterated character by character, and every
        # character would become an argument: a silent, catastrophic
        # difference between one argument and many.
        raise ValueError("the arguments must be a sequence of strings, not one string")
    if isinstance(value, Set | Mapping):
        # An unordered collection has no order to keep, and a mapping has
        # keys rather than arguments. Either way the command line would be
        # whatever the collection happened to yield today.
        raise ValueError("the arguments must be an ordered sequence of strings")
    try:
        args = tuple(value)
    except TypeError:
        # Not a sequence at all. Every other bad value here is a ValueError,
        # and a caller that passes one deserves the same answer, not a
        # TypeError from the tuple() call in the middle of a validator.
        raise ValueError("the arguments must be a sequence of strings") from None
    for arg in args:
        if not isinstance(arg, str):
            raise ValueError(f"an argument is not a string: {arg!r}")
        if "\0" in arg:
            raise ValueError("an argument holds a NUL")
    return args


def _cwd(value: Path | str | None) -> Path | None:
    if value is None:
        return None
    if isinstance(value, str):
        path = Path(value)
    elif isinstance(value, Path):
        path = value
    else:
        raise ValueError(f"the working directory is not a path: {value!r}")
    if "\0" in str(path):
        # A path with a NUL in it cannot be passed to a child: the kernel
        # reads it as the end of the string, and every path after it is
        # silently dropped. Refuse it here, like the executable and the
        # arguments.
        raise ValueError("the working directory holds a NUL")
    return path


def _env(value: Mapping[str, str] | None) -> Mapping[str, str] | None:
    """Copy and freeze the environment, or keep `None` as `None`.

    `None` (inherit) and `{}` (intentionally empty) are DIFFERENT commands,
    so they are never collapsed into one another here.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError(f"the environment is not a mapping: {value!r}")
    env: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key:
            raise ValueError("an environment name is not a non-empty string")
        if "=" in key or "\0" in key:
            raise ValueError(f"{key!r} is not a valid environment name")
        if not isinstance(item, str):
            raise ValueError(f"the value of {key!r} is not a string")
        if "\0" in item:
            raise ValueError(f"the value of {key!r} holds a NUL")
        env[key] = item
    return MappingProxyType(env)


def _fds(value: Iterable[int]) -> tuple[int, ...]:
    if isinstance(value, (str, bytes, bytearray, memoryview)):
        # Text and buffers of bytes here would be iterated number by number,
        # and every number would become a descriptor: `b"\x03"` would mean
        # descriptor 3, and nobody meant that.
        raise ValueError("the passed descriptors must be a sequence of numbers, not text or bytes")
    if isinstance(value, Set | Mapping):
        # The same as the arguments: an unordered collection has no order
        # to keep, and a mapping has keys rather than descriptors.
        raise ValueError("the passed descriptors must be an ordered sequence of numbers")
    try:
        fds = tuple(value)
    except TypeError:
        raise ValueError("the passed descriptors must be a sequence of numbers") from None
    for fd in fds:
        if not isinstance(fd, int) or isinstance(fd, bool) or fd < 0:
            raise ValueError(f"a passed descriptor is not a non-negative integer: {fd!r}")
    return fds
