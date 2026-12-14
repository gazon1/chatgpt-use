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

And one thing it owns since issue #101: **how a tab is closed.** A close is
an exact operation on one tab, never a session-wide sweep, and it says what
it proved:

- `chrome-use tab list` names the tabs the session holds and says, per tab,
  whether the session created it (`ownership`);
- `chrome-use tab close <handle>` closes exactly that tab and reads it back
  (`verifiedAbsent`);
- the bare `chrome-use close` — which ends the whole session and every tab
  it created — is never called from here.

The contract those commands follow was read from chrome-use
`MIN_EXACT_CLOSE_VERSION`; an older CLI cannot prove a close, so a cleanup
does nothing and says so.

The process lifecycle itself is `process.py`'s: one deadline that covers the
whole invocation, one cleanup path, one child stopped.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from ...domain.errors import AppError, ErrorKind, Submitted
from ...domain.turn import CloseOutcome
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
    "MIN_EXACT_CLOSE_VERSION",
    "ChromeUse",
    "OwnedTabs",
    "build_argv",
    "decode_eval_output",
    "find_binary",
    "is_explicit_profile",
    "json_data",
    "parse_version",
    "pick_binary",
    "profile_candidates",
    "version_at_least",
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

#: The chrome-use release whose close contract this adapter was written
#: against.
#:
#: In 1.5.183 `close` stopped reporting tabs it had not proved gone: it reads
#: every tab back and answers `tabsClosed` and `verifiedAbsent`, and `tab close
#: <handle>` closes ONE tab the session created and answers `verifiedAbsent`
#: for it. In 1.5.184 `tab list` names the owner of every tab it lists. Those
#: two facts together are what this adapter needs: a tab it can name, a tab
#: it can prove is its own, and a close that proves the tab is gone. An
#: older CLI cannot, so a cleanup against it does nothing.
MIN_EXACT_CLOSE_VERSION = "1.5.184"

#: A version number in whatever the CLI printed.
_VERSION = re.compile(r"(\d+(?:\.\d+)+)")


def parse_version(text: str) -> tuple[int, ...] | None:
    """The version numbers in whatever the CLI printed, or `None`."""
    match = _VERSION.search(text)
    if match is None:
        return None
    return tuple(int(part) for part in match.group(1).split("."))


def version_at_least(text: str, minimum: str) -> bool:
    """Is the version in `text` at least `minimum`?

    False when the text holds no version at all: a CLI that cannot say what
    it is is not a CLI whose contract is known.
    """
    found = parse_version(text)
    floor = parse_version(minimum)
    if found is None or floor is None:
        return False
    return found >= floor


def json_data(raw: str) -> dict[str, Any]:
    """The `data` object of a `--json` reply.

    The envelope is `{success, data, error, ...}`, and the envelope is the
    answer: a reply is only a confirmation when it says it succeeded. A
    reply that is not JSON at all, one that carries no `success`, and one
    that says `success: false` all have no data to read — and a reply that
    failed is not an empty one (issue #101).
    """
    payload: Any = None
    try:
        payload = json.loads(raw)
    except ValueError:
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            break
    if not isinstance(payload, dict):
        raise AppError(
            ErrorKind.error,
            f"could not read chrome-use's JSON reply: {raw[:200]!r}",
        )
    if payload.get("success") is not True:
        error = payload.get("error")
        detail = error if isinstance(error, str) and error else raw[:200]
        raise AppError(
            ErrorKind.error,
            f"chrome-use reported a failure: {detail}",
        )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise AppError(
            ErrorKind.error,
            f"could not read chrome-use's JSON reply: {raw[:200]!r}",
        )
    return data


class OwnedTabs(NamedTuple):
    """What a session's own tab list proves about its tabs.

    `handles` are the tabs the session created — the only ones a close may
    touch. `unproven` says a tab was listed that nobody could attribute to
    anyone: the cleanup cannot claim that tab is gone.
    """

    handles: list[str]
    unproven: bool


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
        exclusive: bool = False,
    ) -> None:
        self.binary = binary
        self.session = session
        self.cancelled = cancelled
        #: Is this session the run's own?
        #:
        #: A session of the run's own is one whose name was made FOR this
        #: run (`chatgpt-use-<uuid>`): nothing else can be using it, so a
        #: tab that appears in it is this run's. A session another consumer
        #: may be using -- the shared `chatgpt-web`, or a name the user
        #: chose -- proves nothing of the sort: the `created` mark the CLI
        #: puts on a tab speaks for the SESSION, not for the run, and the
        #: surface lock does not cover the other consumers of a session
        #: (issue #101).
        self.exclusive = exclusive
        #: The handle of the tab THIS RUN owns, when the CLI's own tab lists
        #: prove which one that is. A recovery closes exactly this tab: the
        #: `created` mark the CLI puts on a tab speaks for the session, not
        #: for the run, and a session may be shared (issue #101).
        self.tab_handle: str | None = None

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
        """Open a URL in the session's tab, and remember the tab it created.

        The tab this run owns is learned here — but only in a session of the
        run's own. There the CLI's own tab lists are proof: a tab id is
        never reused within a session, and nobody else can be in this
        session, so the tab that APPEARED between the two lists is the tab
        this open created. An open that reused a tab instead creates
        nothing, and then no tab is claimed — a tab this run cannot name is
        a tab this run may not close.

        A session another consumer may be using proves nothing of the sort:
        the very same difference between two lists may hold a tab that
        ANOTHER process created while this open was running. So no tab is
        claimed there, and the recovery of a lost binding closes nothing
        rather than closing a tab of somebody else (issue #101).

        Both lists are best effort: a list that cannot be read proves
        nothing, and the open is never held up for it.
        """
        if not self.exclusive:
            # A session that is not this run's own: the open is done, and no
            # tab is claimed. What the run already proved — if anything —
            # stays proved.
            await self.run(["open", url], timeout=timeout, profile=profile)
            return
        deadline = time.monotonic() + timeout
        before = await self._created_handles(budget=_share(deadline))
        remaining = _left(deadline)
        if remaining <= 0:
            raise AppError(
                ErrorKind.timeout,
                f"chrome-use open {url} timed out",
                submitted=Submitted.no,
            )
        await self.run(["open", url], timeout=remaining, profile=profile)
        after = await self._created_handles(budget=_share(deadline))
        self.tab_handle = _claimed(before, after, self.tab_handle)

    async def version(self, *, timeout: float = 10.0) -> str:
        """What the CLI says its version is.

        The probe's own failures are raised, not swallowed: a CLI that
        cannot say what it is and a probe that timed out are different
        facts, and the caller has to tell them apart.
        """
        return (await self.run(["--version"], timeout=timeout)).strip()

    async def supports_exact_close(self, *, timeout: float = 10.0) -> bool:
        """Can this CLI close ONE exact tab and prove that it is gone?

        True only when the CLI answered with a version at or above the one
        the close contract was read from (`MIN_EXACT_CLOSE_VERSION`). A CLI
        that answered with no version, or with an older one, is not trusted
        with a tab: the answer is False.

        A probe that FAILED is raised, not answered: a timeout and a CLI
        that cannot say what it is are different facts, and only the second
        one is a missing capability.
        """
        return version_at_least(await self.version(timeout=timeout), MIN_EXACT_CLOSE_VERSION)

    async def owned_tabs(self, *, timeout: float) -> OwnedTabs:
        """What the session's own tab list proves about its tabs.

        The session's own list, never the profile's: chrome-use answers with
        the tabs it holds and says, per tab, whether the session created it
        (`ownership`). A tab the session only adopted, or one that belongs to
        the user, is not ours and is left alone.

        A row the CLI attributes to nobody is left alone too, and reported
        as unproven: a browser chrome-use launched itself reports no
        ownership at all, and a tab nobody can prove is ours is not closed.
        The same goes for a row that cannot be read at all, and for a row
        that says `created` without naming the tab: the ownership of a tab
        we cannot name is not a proof.
        """
        data = await self._data(["tab", "list"], timeout=timeout)
        rows = data.get("tabs")
        if not isinstance(rows, list):
            raise AppError(
                ErrorKind.error,
                "chrome-use tab list did not answer with a tab list",
            )
        handles: list[str] = []
        unproven = False
        for row in rows:
            if not isinstance(row, dict):
                # A row that is not a row says nothing about any tab: the
                # list holds something we cannot read, and the cleanup does
                # not claim that it is gone.
                unproven = True
                continue
            ownership = row.get("ownership")
            if ownership == "created":
                handle = row.get("tabId")
                if _is_handle(handle):
                    handles.append(handle)
                else:
                    # `created` without a handle we can close by: the tab is
                    # ours, and we cannot say which one it is.
                    unproven = True
            elif ownership in ("adopted", "foreign"):
                # Not ours, and not an error either: the session holds the
                # tab, but it did not create it.
                continue
            else:
                # No ownership at all, or one this CLI never defined:
                # nobody can attribute the tab, so it is not closed.
                unproven = True
        return OwnedTabs(handles, unproven)

    async def close_tab(self, handle: str, *, timeout: float) -> CloseOutcome:
        """Close one tab by its handle, and say what was proved.

        The CLI closes the tab and reads it back: `verifiedAbsent` is the
        proof that it is gone. A reply without that proof is `open` — the
        tab may still be there.
        """
        try:
            data = await self._data(["tab", "close", handle], timeout=timeout)
        except AppError as exc:
            if exc.kind is ErrorKind.cancelled:
                # A cancellation is not a close that failed: it is the
                # caller's own stop, and it travels on.
                raise
            return _close_failure(exc)
        if data.get("verifiedAbsent") is True:
            return CloseOutcome.closed
        return CloseOutcome.open

    async def close_owned(self, *, timeout: float = CLOSE_TIMEOUT) -> CloseOutcome:
        """Close the tab this run owns — that one tab, if it can name it.

        The recovery of a lost browser binding closes ONE tab: the one this
        run created and named. A run that cannot name its tab closes
        nothing: the tabs of another consumer of the same session are not
        this run's to close, however the CLI marks them.

        The close honours the caller's cancellation: the recovery is part
        of the work, not a cleanup that follows it.
        """
        handle = self.tab_handle
        if handle is None:
            # Nothing is known to be ours, so nothing is closed — and
            # nothing is claimed either.
            return CloseOutcome.open
        try:
            deadline = time.monotonic() + timeout
            remaining = _left(deadline)
            if remaining <= 0:
                return CloseOutcome.timeout
            try:
                supported = await self.supports_exact_close(timeout=remaining)
            except AppError as exc:
                if exc.kind is ErrorKind.cancelled:
                    raise
                return _close_failure(exc)
            if not supported:
                return CloseOutcome.unsupported
            remaining = _left(deadline)
            if remaining <= 0:
                return CloseOutcome.timeout
            return await self.close_tab(handle, timeout=remaining)
        finally:
            # The tab is either gone or its state is unknown, and an unknown
            # state is not a reason to close it again: the run does not try a
            # second time, it opens a fresh tab instead. A close that was cut
            # off counts as tried too.
            self.tab_handle = None

    async def close_tabs(
        self, *, timeout: float = CLOSE_TIMEOUT, ignore_cancel: bool = False
    ) -> CloseOutcome:
        """Close the tabs this session created, by handle, and say what was proved.

        Exact, bounded and idempotent: every tab is closed with `tab close
        <handle>` and the reply has to say the tab is gone. Nothing is closed
        by title, by URL or by position, no tab of another session is touched,
        and no process is killed.

        Only a session of the run's own is swept. The `created` mark the CLI
        puts on a tab speaks for the SESSION: in a session another consumer
        may be using, those tabs may be theirs, and a run closes nothing
        there (issue #101).

        A CLI that cannot close an exact tab is not asked to: the answer is
        `unsupported` and nothing is closed.

        The whole cleanup has ONE budget: the version check, the list and
        every close share it, so a cleanup cannot outlive the work it
        follows. When the budget is spent, no new command is started — the
        tab that is still open is reported as open, not as closed.

        `ignore_cancel` runs the close without the caller's cancel flag: a
        cleanup that a cancellation kills half-way is not a cleanup.
        """
        if not self.exclusive:
            # A session that is not this run's own is never swept: nothing is
            # closed, and nothing is claimed.
            return CloseOutcome.open
        deadline = time.monotonic() + timeout
        cleaner = ChromeUse(self.binary, self.session, exclusive=True) if ignore_cancel else self

        remaining = _left(deadline)
        if remaining <= 0:
            return CloseOutcome.timeout
        try:
            supported = await cleaner.supports_exact_close(timeout=remaining)
        except AppError as exc:
            # The probe itself failed: a timeout is a timeout and a broken
            # CLI is a failure. Neither of them is a missing capability.
            return _close_failure(exc)
        if not supported:
            return CloseOutcome.unsupported

        remaining = _left(deadline)
        if remaining <= 0:
            return CloseOutcome.timeout
        try:
            owned = await cleaner.owned_tabs(timeout=remaining)
        except AppError as exc:
            return _close_failure(exc)
        outcome = CloseOutcome.closed
        for handle in owned.handles:
            remaining = _left(deadline)
            if remaining <= 0:
                # The budget is spent: this tab stays open, and the cleanup
                # says so instead of claiming a tab it did not close.
                return CloseOutcome.timeout
            outcome = _worse(outcome, await cleaner.close_tab(handle, timeout=remaining))
        if owned.unproven:
            # A tab was listed that nobody could attribute to anyone: it may
            # still be open, so the cleanup does not claim it is gone.
            outcome = _worse(outcome, CloseOutcome.open)
        return outcome

    async def _data(self, args: Sequence[str], *, timeout: float) -> dict[str, Any]:
        """The `data` object of one `--json` reply."""
        return json_data(await self.run(["--json", *args], timeout=timeout))

    async def _created_handles(self, *, budget: float) -> set[str] | None:
        """The handles of the tabs the session created, or `None`.

        `None` when the CLI cannot say: a list that cannot be read proves
        nothing about which tab is new, and a tab nobody can name is not a
        tab this run may close.
        """
        try:
            owned = await self.owned_tabs(timeout=budget)
        except AppError:
            return None
        if owned.unproven:
            # A row nobody could attribute to anyone: the list is not
            # complete, so it cannot say which tab appeared.
            return None
        return set(owned.handles)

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


def _close_failure(exc: AppError) -> CloseOutcome:
    """What a close attempt that raised was.

    A timeout is a timeout, a command the CLI does not know is an
    unsupported capability, and everything else is a failure.
    """
    if exc.kind is ErrorKind.timeout:
        return CloseOutcome.timeout
    message = exc.message.lower()
    if "unknown command" in message or "unrecognized" in message:
        return CloseOutcome.unsupported
    return CloseOutcome.failed


def _left(deadline: float) -> float:
    """What is left of the cleanup's budget, in seconds.

    Zero or less when the budget is spent. The caller checks it before
    every external operation, so an expired deadline stops the cleanup
    instead of buying every tab a timeout of its own.
    """
    return deadline - time.monotonic()


def _share(deadline: float) -> float:
    """What a probe may spend of what is left of a budget.

    A fifth of it, and never more than five seconds: the probe is a
    nicety, and the work it follows is the point.
    """
    return max(0.1, min(5.0, _left(deadline) / 5.0))


def _claimed(before: set[str] | None, after: set[str] | None, previous: str | None) -> str | None:
    """The handle of the tab this run owns, if the CLI's lists prove it.

    A tab id is never reused within a session, so the tab that appeared
    between the two lists is the one this run created. When nothing
    appeared, the open reused a tab instead — and a reused tab is not this
    run's to close, unless it is the one this run claimed before.

    This is proof only in a session of the run's own: in a session another
    consumer may be using, the tab that appeared may be theirs. The caller
    decides that, and never calls this for a shared session.
    """
    if after is None:
        return previous
    if before is not None:
        appeared = after - before
        if len(appeared) == 1:
            return appeared.pop()
    if previous is not None and previous in after:
        return previous
    return None


def _is_handle(value: Any) -> bool:
    """Is this a handle the CLI could name a tab by?

    A handle is a name: not empty, and nothing but the name itself. A row
    whose handle cannot be a handle does not name a tab we may close.
    """
    return isinstance(value, str) and bool(value) and not any(char.isspace() for char in value)


#: How bad each outcome is. The cleanup reports the worst thing that
#: happened, not the last one: a later, milder close does not make a failed
#: one go away.
_SEVERITY: dict[CloseOutcome, int] = {
    CloseOutcome.closed: 0,
    CloseOutcome.open: 1,
    CloseOutcome.unsupported: 2,
    CloseOutcome.timeout: 3,
    CloseOutcome.failed: 4,
}


def _worse(first: CloseOutcome, second: CloseOutcome) -> CloseOutcome:
    """The worse of two outcomes."""
    return first if _SEVERITY[first] >= _SEVERITY[second] else second


def _detail(stdout: str, stderr: str) -> str:
    """What a failed child said: the last lines of stderr, or of stdout."""
    tail = [line for line in stderr.splitlines() if line.strip()][-3:]
    detail = " / ".join(tail) if tail else stdout.strip()
    return detail[:300]
