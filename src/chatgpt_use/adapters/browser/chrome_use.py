"""The one adapter that runs `chrome-use`.

Every browser process call in this project goes through here. Three things
live in this module and nowhere else:

- **Where the binary is.** A companion binary next to this executable wins,
  then `PATH`, then the usual install spots. Suffix order outranks directory
  order, so a real `.exe` anywhere beats a `.cmd` shim earlier on `PATH`.
- **What the argument vector is.** Always
  `<binary> [--profile <profile>] <subcommand> <args...> --session <session>`.
- **How a call fails.** A timeout is a timeout, a cancellation is a
  cancellation, and a non-zero exit is a failure with the child's own last
  lines in the message — never one vague "the command failed".

The process lifecycle itself is `process.py`'s: one deadline that covers the
whole invocation, one cleanup path, one child stopped.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from ...domain.errors import AppError, ErrorKind, Submitted
from .process import (
    ProcessCancelled,
    ProcessFailed,
    ProcessSpawnError,
    ProcessTimeout,
    run_process,
)

__all__ = [
    "BIN_CANDIDATES",
    "BIN_SUFFIXES",
    "CLOSE_TIMEOUT",
    "ChromeUse",
    "build_argv",
    "decode_eval_output",
    "find_binary",
    "is_explicit_profile",
    "pick_binary",
    "profile_candidates",
]

#: The names `chrome-use` is known under, newest first.
BIN_CANDIDATES: tuple[str, ...] = (
    "chrome-use",
    "agent-browser",
    "agent-browser-stealth",
    "abs",
)

#: The executable suffixes tried on `PATH`. Unix has none: the name is the file.
BIN_SUFFIXES: tuple[str, ...] = ("",)

#: Closing the session's tab is best effort and never raises.
CLOSE_TIMEOUT = 15.0


def binary_tiers() -> tuple[tuple[Path, ...], ...]:
    """Where to look for the binary, in order.

    The first tier is the directory of the running program: a portable
    install keeps `chrome-use` next to `chatgpt-use`, which makes it work
    even when `PATH` is full or stale.
    """
    import sys

    beside: tuple[Path, ...] = ()
    program = sys.argv[0] if sys.argv and sys.argv[0] else ""
    if program:
        beside = (Path(program).resolve().parent,)
    elif sys.executable:
        beside = (Path(sys.executable).resolve().parent,)
    path_var = os.environ.get("PATH", "")
    on_path = tuple(Path(part) for part in path_var.split(os.pathsep) if part)
    usual: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        usual.append(Path(local) / "Programs" / "chrome-use")
    home = Path.home()
    usual.append(home / "chrome-tools")
    usual.append(home / ".local" / "bin")
    return (beside, on_path, tuple(usual))


def pick_binary(
    names: Sequence[str],
    tiers: Sequence[Sequence[Path]],
    suffixes: Sequence[str],
) -> Path | None:
    """The first existing `<dir>/<name><suffix>`.

    Suffix order outranks directory order: a better kind of binary anywhere
    wins over a worse one earlier in the search.
    """
    for suffix in suffixes:
        for dirs in tiers:
            for name in names:
                for directory in dirs:
                    candidate = directory / f"{name}{suffix}"
                    if candidate.is_file():
                        return candidate
    return None


def find_binary() -> Path | None:
    """The `chrome-use` to drive, or `None` when there is none."""
    return pick_binary(BIN_CANDIDATES, binary_tiers(), BIN_SUFFIXES)


def profile_candidates(profile: str, detected: Sequence[str] = ()) -> tuple[str | None, ...]:
    """The Chrome profiles to try, in order.

    `None` means "relay": no `--profile` flag at all. `relay`, `off` and
    `current` mean the relay and nothing else; `auto` means the relay first
    and then the profiles that were detected as signed in; anything else is
    an explicit profile name.
    """
    normalized = profile.strip().lower()
    if normalized in ("relay", "off", "current"):
        return (None,)
    if normalized == "auto":
        return (None, *detected)
    return (profile.strip(),)


def is_explicit_profile(profile: str) -> bool:
    """Is this a named Chrome profile, rather than one of the mode keywords?

    An explicit name is an instruction about WHICH Chrome to drive, so it
    must not be papered over by reusing whatever tab the session happens to
    have open — that tab may belong to another profile entirely.
    """
    return profile.strip().lower() not in ("relay", "off", "current", "auto")


def build_argv(
    binary: Path | str,
    args: Sequence[str],
    *,
    session: str,
    profile: str | None = None,
) -> list[str]:
    """The argument vector of one `chrome-use` call."""
    argv = [str(binary)]
    if profile is not None:
        argv += ["--profile", profile]
    argv += list(args)
    argv += ["--session", session]
    return argv


def decode_eval_output(raw: str) -> Any:
    """The value the page returned, from `chrome-use`'s output.

    The convention: the page does `return JSON.stringify(value)` and
    `chrome-use` prints *that* string JSON-encoded — so the output is
    decoded twice, once to get the inner JSON text and once to parse it. A
    line that is not JSON at all is skipped, and the last decodable line
    wins.
    """
    for line in reversed(raw.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            inner = json.loads(line)
        except ValueError:
            continue
        if isinstance(inner, str):
            try:
                return json.loads(inner)
            except ValueError:
                # Not JSON-parseable: it is a plain string value.
                return inner
        return inner
    raise AppError(
        ErrorKind.error,
        f"could not parse chrome-use eval output: {raw[:200]!r}",
    )


class ChromeUse:
    """The `chrome-use` command line, as one async adapter.

    The binary and the session name are fixed for the life of the object;
    the profile may vary per call, because the connect path tries several.
    """

    def __init__(
        self,
        binary: Path | str,
        session: str,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self.binary = binary
        self.session = session
        self.cancelled = cancelled

    async def run(
        self,
        args: Sequence[str],
        *,
        timeout: float,
        profile: str | None = None,
    ) -> str:
        """Run one `chrome-use` subcommand and return its stdout."""
        argv = build_argv(self.binary, args, session=self.session, profile=profile)
        try:
            result = await run_process(argv, timeout=timeout, cancelled=self.cancelled)
        except ProcessTimeout as exc:
            raise AppError(
                ErrorKind.timeout,
                f"chrome-use {list(args)} timed out after {exc}",
                submitted=Submitted.no,
            ) from exc
        except ProcessCancelled as exc:
            # The adapter knows the child was killed, not whether the prompt it
            # carried reached ChatGPT — and it does not know whether the
            # command it was running was a submit, so it cannot say. The
            # layer above does know: the turn knows when it dispatched a
            # submit action, and it raises the cancellation as `unknown`
            # from that moment on (issue #43). Until then "no" is the
            # honest answer: nothing was sent.
            raise AppError(
                ErrorKind.cancelled,
                f"chrome-use {list(args)} was cancelled and killed",
                submitted=Submitted.no,
            ) from exc
        except ProcessSpawnError as exc:
            raise AppError(ErrorKind.error, f"could not run {self.binary}: {exc}") from exc
        except ProcessFailed as exc:
            raise AppError(
                ErrorKind.error,
                f"chrome-use {list(args)} failed (exit {exc.returncode}): "
                f"{_detail(exc.stdout, exc.stderr)}",
            ) from exc
        return result.stdout

    async def eval(self, js: str, *, timeout: float) -> Any:
        """Run JS in the page and return the value it produced."""
        raw = await self.run(["eval", js], timeout=timeout)
        return decode_eval_output(raw)

    async def open(self, url: str, *, timeout: float, profile: str | None = None) -> None:
        """Open a URL in the session's tab."""
        await self.run(["open", url], timeout=timeout, profile=profile)

    async def close(self, timeout: float = CLOSE_TIMEOUT) -> None:
        """Close the session's tab — best effort, never raises.

        The timeout is the caller's: a close that is cleanup must not outlive
        the budget the caller gave the whole call.
        """
        with contextlib.suppress(AppError):
            await self.run(["close"], timeout=timeout)

    async def click(self, selector: str, *, timeout: float) -> None:
        """Click the first element matching `selector`."""
        await self.run(["click", selector], timeout=timeout)

    async def press(self, key: str, *, timeout: float, selector: str | None = None) -> None:
        """Press a key, in a control when the focus may have moved.

        The control is named so that the key goes where it is meant to:
        a rename that is saved by an Enter has to reach the field the
        rename opened, not whatever the page focused last.
        """
        args = ["press", key]
        if selector:
            args += ["--selector", selector]
        await self.run(args, timeout=timeout)

    async def upload(self, paths: Sequence[str], *, timeout: float) -> None:
        """Upload files into the composer."""
        await self.run(["upload", *paths], timeout=timeout)


def _detail(stdout: str, stderr: str) -> str:
    """What a failed child said: the last lines of stderr, or of stdout."""
    tail = [line for line in stderr.splitlines() if line.strip()][-3:]
    detail = " / ".join(tail) if tail else stdout.strip()
    return detail[:300]
