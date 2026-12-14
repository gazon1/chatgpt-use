"""Local tool execution: the facade the agent loop and remote MCP call.

This is the dispatcher, not the implementation. Each family lives in its own
module — `filesystem` (read/write/edit/list), `search` (grep on ripgrep),
`shell`, `skills`, and `adapters/git` for git — and this class wires them to one
workspace, one permission mode and one approval decision.

It knows the domain (ToolSpec/ToolResult shapes are domain packets) and
nothing else from the project but the boundary map allows: the ports it
implements (`application.ports`), the git facade (`adapters/git`) and the
shared bounded capture (`adapters.process.output`). No application use case,
no CLI, no browser, no other adapter.

Paths are confined to a workspace root. Shell commands are gated by the frozen
permission policy. Results are capped at the contract's limit.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from ...domain.enums import PermissionMode
from ...domain.packets import ToolOutcome
from ..git.command import GitError
from ..git.command import GitFacade as _GitFacade
from . import filesystem, skills
from . import search as search_tool
from . import shell as shell_tool
from .catalog import (
    RESULT_MAX_CHARS,
    TRUNCATION_NOTE,
    WRITE_MAX_BYTES,
    tool_spec,
)
from .policy import gate_command
from .skills import SkillRoots, parse_skill_frontmatter

#: Re-exported so a caller can size a command against the real cap.
SHELL_OUTPUT_CAP = shell_tool.BASH_OUTPUT_CAP

__all__ = [
    "SHELL_OUTPUT_CAP",
    "ApprovalDenied",
    "SkillRoots",
    "ToolExecutor",
    "parse_skill_frontmatter",
    "read_window",
    "resolve_path",
]

#: Re-exported limits that live with the module that enforces them, so a
#: caller (and the tests) can read one name instead of guessing a module.
READ_WINDOW_LINES = filesystem.READ_WINDOW_LINES
READ_MAX_LINES = filesystem.READ_MAX_LINES
READ_MAX_CHARS = filesystem.READ_MAX_CHARS
LIST_MAX_ENTRIES = filesystem.LIST_MAX_ENTRIES
GREP_MAX_MATCHES = search_tool.GREP_MAX_MATCHES
GIT_OUTPUT_CAP = 20_000

#: The largest file `edit_file` will read and rewrite.
EDIT_MAX_BYTES = 8_000_000


#: The cancel flag of the CURRENT call, when the caller supplies one.
#:
#: A remote MCP call arrives on a worker thread while the executor is shared,
#: so the flag cannot be a field of the executor: two concurrent calls would
#: overwrite each other's. `anyio.to_thread` copies the context into the worker,
#: so a `ContextVar` set inside `execute` is visible to every handler of THAT
#: call and to no other.
_CALL_CANCEL: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "chatgpt_use_call_cancel", default=None
)


class ApprovalDenied(RuntimeError):
    pass


def _private_directory(directory: Path) -> None:
    """Make the state directory owner-only.

    The shell's state holds the exported environment, and in the dangerous
    permission mode that environment carries the secrets the process
    inherited. A world-readable directory means another local user can read
    them, so the directory is made private before anything is written into
    it (review R16).
    """
    try:
        directory.chmod(0o700)
    except OSError as exc:
        raise OSError(
            f"cannot make {directory} owner-only ({exc}); refusing to keep shell state there"
        ) from exc


@dataclass(frozen=True, slots=True)
class _Facts:
    """What a tool call DID, beside the text it answered with.

    The text says what the call RETURNED; these say what it COVERED. A diff
    cut at the cap and the whole diff are the same text to a reader who does
    not know which one it was, so the facts travel beside the text instead of
    being parsed back out of it (review P1.3).
    """

    text: str
    #: What the call did: "diff", "read", "grep", "write", "list", "exec".
    operation: str
    #: Did the call do the WHOLE of what it was asked?
    complete: bool = True
    #: Why not, when it did not.
    partial_reason: str = ""
    #: The paths it read or touched, relative to the workspace root.
    paths: tuple[str, ...] = ()


@dataclass(slots=True)
class _ShellSession:
    """The persistent terminal's saved state, and the lock that guards it.

    `cwd` and `env` are two shared files. A remote MCP server runs every tool
    call in its own worker thread, so two `bash` calls can interleave: each
    restores the state, runs, and saves — and the last writer wins, losing the
    other call's `cd` or `export`.

    The lock covers the WHOLE cycle. It is held by the tool call rather than by
    the shell process, because the files are the shared thing.
    """

    state_dir: Path
    timeout_secs: int
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        _private_directory(self.state_dir)
        for name in ("cwd", "env"):
            with contextlib.suppress(FileNotFoundError):
                (self.state_dir / name).unlink()


#: How long `close()` waits for the shell calls in flight to finish.
CLOSE_TIMEOUT = 5.0

#: How long a shell call waits for a process an EARLIER call could not stop.
#:
#: The wait is bounded: a process that refuses every stop is a failure of
#: the call that wanted to start, not a reason to hang for ever.
OWNERSHIP_TIMEOUT = 2.0


@dataclass(slots=True)
class _ShellLifecycle:
    """The one protocol for the shell calls in flight and the processes they own.

    The executor owns a shell call from the moment it starts until its
    result has been handled in full, and it owns a process from the moment
    the library hands it back until the process is provably gone. Both are
    facts about ONE state, so they live in ONE place and are changed under
    ONE lock - and the promise `close()` makes is kept by that lock: a
    successful close means the executor owns nothing that runs.

    The lock is a CONDITION and not a plain lock, because `close()` has to
    WAIT for the calls in flight: the call that ends wakes the waiter, so
    there is no polling and no sleep between the two.

    The processes are stopped under a lock of their own, so two threads
    never stop one handle at the same time. The handle is kept in the
    registry until the stop is CONFIRMED: a handle that is being stopped is
    still owned, and a `close()` that ran in between has to see it.
    """

    condition: threading.Condition = field(default_factory=threading.Condition)
    #: The shell calls that are running against the executor right now.
    active: int = 0
    #: Set by `close()`. No new shell call may start after it.
    closing: bool = False
    #: The processes the executor still owns.
    owned: list[Any] = field(default_factory=list)
    #: Held while a handle is being stopped.
    stopping: threading.Lock = field(default_factory=threading.Lock)

    def begin(self) -> None:
        """Take a slot for a shell call that is about to start.

        The slot is taken BEFORE the call runs and is given back only when
        its result has been handled in full, so `close()` can never see an
        idle executor while a call still owns a process.
        """
        with self.condition:
            if self.closing:
                raise RuntimeError("bash: executor is closed")
            self.active += 1
        try:
            self._resolve_ownership()
        except BaseException:
            self.end()
            raise

    def _resolve_ownership(self) -> None:
        """Refuse to start beside a process the executor still owns.

        A process the executor could not stop is NOT bypassed by the next
        call: the call is refused instead, so the ownership is resolved (or
        reported) before anything else runs.

        The REGISTRY is asked, and not a snapshot of it: a process may be
        registered by another call WHILE this preflight runs - that call
        registers its handle before it stops it - and a preflight that
        concluded from its own snapshot that everything was handled would
        let this call start beside a process it knows nothing about.

        So the wait is for the OTHER call to finish its own stop: the
        registry is asked again, and the wait ends as soon as it is empty.
        It is bounded, because a process that nobody can stop must not hold
        every later call for ever.
        """
        deadline = time.monotonic() + OWNERSHIP_TIMEOUT
        while True:
            self.stop_owned()
            with self.condition:
                if not self.owned:
                    return
                left = deadline - time.monotonic()
                if left <= 0:
                    raise RuntimeError("bash: a previously un-stopped process is still running")
                # The condition is notified when a handle is registered and
                # when one is given back, so the wait ends with the news
                # and not with a poll.
                self.condition.wait(timeout=left)

    def end(self) -> None:
        """Give the slot back: the call and everything it owned are handled."""
        with self.condition:
            if self.active > 0:
                self.active -= 1
            self.condition.notify_all()

    def own(self, handle: Any) -> None:
        """Take a process the library handed back into the registry."""
        with self.condition:
            self.owned.append(handle)
            self.condition.notify_all()

    def stop(self, handle: Any) -> bool:
        """Stop one owned process, and give it back when it is gone.

        The stop happens under the stopping lock, so two threads never stop
        the same handle at the same time, and a handle another thread has
        already stopped is not stopped again: it is simply gone, and the
        answer says so.
        """
        with self.stopping:
            with self.condition:
                if not any(item is handle for item in self.owned):
                    return True
            stopped = _stop_handle(handle)
            if stopped:
                self.release(handle)
            return stopped

    def release(self, handle: Any) -> None:
        """Give a process back: it is gone, and the executor keeps nothing."""
        with self.condition:
            for index in range(len(self.owned) - 1, -1, -1):
                if self.owned[index] is handle:
                    del self.owned[index]
                    break
            self.condition.notify_all()

    def stop_owned(self) -> list[Any]:
        """Stop every process the executor owns; return the ones that survived.

        A handle is removed from the registry only after its stop was
        CONFIRMED, so an un-stopped process stays owned - for the next
        attempt, and for `close()` to report.

        The list of handles is taken UNDER the stopping lock, so two
        threads never stop the same handle: the second one waits for the
        first, and then finds the handle either gone from the registry or
        still there to try again.
        """
        with self.stopping:
            with self.condition:
                handles = list(self.owned)
            stopped: list[Any] = []
            remaining: list[Any] = []
            for handle in handles:
                if _stop_handle(handle):
                    stopped.append(handle)
                else:
                    remaining.append(handle)
            for handle in stopped:
                self.release(handle)
        return remaining

    def close(self) -> bool:
        """Stop what the executor owns. True when nothing of it is left.

        The wait for the calls in flight is bounded: a call that does not
        end is a failure of the close, not a reason to hang for ever.
        """
        with self.condition:
            self.closing = True
            deadline = time.monotonic() + CLOSE_TIMEOUT
            while self.active > 0:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.condition.wait(timeout=left)
            idle = self.active == 0
        # The processes are stopped even when a call is still running: the
        # close failed, and stopping what it can is the best it can do.
        self.stop_owned()
        with self.condition:
            # The REGISTRY is the answer, not the return of the stop: a
            # handle that was stopped meanwhile is gone, and one that was
            # not is still owned.
            return idle and not self.owned


def _stop_handle(handle: Any) -> bool:
    """Stop one owned process, and say whether it is gone."""
    try:
        return bool(shell_tool.stop_left_running(handle))
    except Exception:
        return False


@dataclass(slots=True)
class ToolExecutor:
    """Execute the frozen local tool catalog against one workspace."""

    cwd: Path
    permission_mode: PermissionMode = PermissionMode.safe
    auto_approve: bool = True
    skills: SkillRoots = field(default_factory=SkillRoots)
    shell: _ShellSession | None = None
    #: A cancel flag shared with the caller. Set it and a running shell
    #: command is killed, not merely stopped being awaited.
    cancelled: threading.Event | None = None
    #: How long one shell command may run.
    shell_timeout: int = shell_tool.DEFAULT_BASH_TIMEOUT
    _approval: Any = field(default=None, repr=False)
    _facade: Any = field(default=None, repr=False)
    #: The workspace's held root descriptor, opened on first use.
    _tree: Any = field(default=None, repr=False)
    #: The shell calls in flight and the processes they own.
    _lifecycle: _ShellLifecycle = field(default_factory=_ShellLifecycle, repr=False)

    @classmethod
    def persistent(
        cls,
        *,
        cwd: Path,
        permission_mode: PermissionMode = PermissionMode.safe,
        auto_approve: bool = True,
        skills: SkillRoots | None = None,
        state_dir: Path,
        bash_timeout: int,
        cancelled: threading.Event | None = None,
    ) -> ToolExecutor:
        return cls(
            cwd=cwd,
            permission_mode=permission_mode,
            auto_approve=auto_approve,
            skills=skills or SkillRoots(),
            shell=_ShellSession(state_dir=state_dir, timeout_secs=bash_timeout),
            shell_timeout=bash_timeout,
            cancelled=cancelled,
        )

    @property
    def _cancel(self) -> threading.Event | None:
        """The flag the handlers poll: this CALL's, else the executor's own.

        `cancelled` is the instance-level flag the local agent loop sets; a
        remote MCP call supplies its own for the duration of one call, so two
        concurrent calls cannot cancel each other.
        """
        return _CALL_CANCEL.get() or self.cancelled

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str = "",
        cancelled: threading.Event | None = None,
    ) -> ToolOutcome:
        """Run one tool call.

        `cancelled` is the caller's flag for THIS call. It reaches the shell,
        git and grep, which poll it and kill their process groups — a remote
        client that cancels a long `bash` must stop the child, not just the
        wait (review P1.3).
        """
        token = _CALL_CANCEL.set(cancelled) if cancelled is not None else None
        try:
            facts = self._dispatch(name, arguments)
            return ToolOutcome(
                id=call_id,
                ok=True,
                content=_cap(facts.text),
                operation=facts.operation,
                complete=facts.complete,
                partial_reason=facts.partial_reason,
                paths=facts.paths,
            )
        except ApprovalDenied as exc:
            return ToolOutcome(id=call_id, ok=False, content=str(exc))
        except Exception as exc:  # tool errors become tool results
            return ToolOutcome(id=call_id, ok=False, content=str(exc))
        finally:
            if token is not None:
                _CALL_CANCEL.reset(token)

    # -- dispatch ------------------------------------------------------------

    def _dispatch(self, name: str, args: dict[str, Any]) -> _Facts:
        handlers = {
            "read_file": self._read_file,
            "write_file": self._write_file,
            "edit_file": self._edit_file,
            "list_dir": self._list_dir,
            "grep": self._grep,
            "bash": self._bash,
            "git_status": self._git_status,
            "git_diff": self._git_diff,
            "git_log": self._git_log,
            "git_show": self._git_show,
            "git_blame": self._git_blame,
            "list_skills": self._list_skills,
            "read_skill": self._read_skill,
        }
        handler = handlers.get(name)
        if handler is None:
            raise ValueError(f"unknown tool: {name}")
        _validate(name, args)
        return handler(args)

    # -- helpers -------------------------------------------------------------

    def _require_string(self, args: dict[str, Any], key: str) -> str:
        value = args.get(key)
        if not isinstance(value, str):
            raise ValueError(f"missing required string field: {key}")
        return value

    def _resolve(
        self,
        raw: str,
        *,
        must_exist: bool = False,
        allow_absolute: bool = True,
    ) -> Path:
        return resolve_path(self.cwd, raw, must_exist=must_exist, allow_absolute=allow_absolute)

    def _workspace(self) -> filesystem.Tree:
        """The workspace's held root descriptor, opened once.

        The file tools name their targets RELATIVE to this descriptor, so a
        component swapped for a symlink after the workspace check is refused
        instead of followed, and the path is not walked a second time.
        """
        if self._tree is None:
            self._tree = filesystem.Tree.open(self.cwd)
        return self._tree

    def _refuse_if_cancelled(self, name: str) -> None:
        """A cancelled call does no work — and above all, changes no file.

        The flag is the caller's "stop". The tools that spawn a child poll it,
        but a file write has no child to poll: without this check a request
        that arrived while a shutdown ran would still change the project
        after the caller was told the call was cancelled.
        """
        cancel = self._cancel
        if cancel is not None and cancel.is_set():
            raise ValueError(f"{name} was cancelled")

    def _approve(self, description: str) -> None:
        if self.auto_approve:
            return
        if self._approval is not None:
            allowed = bool(self._approval(description))
        else:
            allowed = _prompt_approval(description)
        if not allowed:
            raise ApprovalDenied(f"{description.split(':', 1)[0]}: denied by user")

    # -- tools ---------------------------------------------------------------

    def _read_file(self, args: dict[str, Any]) -> _Facts:
        tree = self._workspace()
        relative = tree.resolve(self._require_string(args, "path"), must_exist=True)
        offset = _int_arg(args.get("offset"), default=1, minimum=1)
        limit = _int_arg(args.get("limit"), default=filesystem.READ_WINDOW_LINES, minimum=1)
        limit = min(limit, filesystem.READ_MAX_LINES)
        # Streamed: only the requested window is read, so a huge file costs the
        # window and not the file.
        return _Facts(
            tree.read_window(
                relative, offset=offset, limit=limit, max_chars=filesystem.READ_MAX_CHARS
            ),
            "read",
            paths=(relative,),
        )

    def _write_file(self, args: dict[str, Any]) -> _Facts:
        tree = self._workspace()
        raw_path = self._require_string(args, "path")
        content = self._require_string(args, "content")
        relative = tree.resolve(raw_path)
        data = content.encode("utf-8")
        if len(data) > WRITE_MAX_BYTES:
            raise ValueError(
                f"write_file: {len(data)} bytes is over the {WRITE_MAX_BYTES} byte limit"
            )
        self._approve(
            f"write_file: overwrite/create {tree.display(relative)!r} ({len(data)} bytes)"
        )
        self._refuse_if_cancelled("write_file")
        # Component by component, relative to verified descriptors: a
        # `mkdir(parents=True)` walks the PATH, so a component swapped for a
        # symlink after the resolution would create the directory OUTSIDE the
        # workspace, and the write's later refusal would not undo it (review P2).
        parent = relative.rpartition("/")[0]
        if parent:
            tree.ensure_directory(parent)
        tree.write(relative, data)
        return _Facts(f"written: {tree.display(relative)}", "write", paths=(relative,))

    def _edit_file(self, args: dict[str, Any]) -> _Facts:
        tree = self._workspace()
        plain_path = self._require_string(args, "path")
        old = self._require_string(args, "old_string")
        new = self._require_string(args, "new_string")
        # The size of the two patterns is the schema's job (`maxLength` in
        # `catalog.ARG_LIMITS`, applied by `_validate` before this runs). The
        # FILE size is not a schema question, so it is checked here.
        relative = tree.resolve(plain_path, must_exist=True)
        # Read through a VERIFIED descriptor (review P3): a `path.stat()` and a
        # `path.read_text()` are two separate path walks, so a component
        # swapped between them made the size check describe one file and the
        # read return another — possibly one outside the workspace.
        text, identity = filesystem.read_verified_in_tree(
            tree.fd, relative, limit=EDIT_MAX_BYTES, tool="edit_file"
        )
        count = text.count(old)
        if count == 0:
            raise ValueError(f"edit_file: old_string not found in {tree.display(relative)}")
        if count > 1:
            raise ValueError(
                f"edit_file: old_string matches {count} times in {tree.display(relative)} — "
                "include more context to make it unique"
            )
        self._approve(f"edit_file: 1 replacement in {tree.display(relative)!r}")
        self._refuse_if_cancelled("edit_file")
        # The IDENTITY the text was read from travels with the write (review
        # R14): reading and replacing are two opens of the same NAME, so
        # without this the edit computed from file A could be renamed over a
        # file B that took the name in between. The write refuses rather than
        # overwriting something this call did not read.
        filesystem.atomic_write_in_tree(
            tree.fd, relative, text.replace(old, new, 1).encode("utf-8"), expect=identity
        )
        return _Facts(
            f"edited {tree.display(relative)} (1 replacement)", "write", paths=(relative,)
        )

    def _list_dir(self, args: dict[str, Any]) -> _Facts:
        tree = self._workspace()
        raw = args.get("path")
        relative = tree.resolve(raw if isinstance(raw, str) and raw else ".", must_exist=True)
        # The budget bounds the WALK, not only the printed lines: the old
        # shape sorted the whole tree and then sliced it.
        try:
            lines, traversal = tree.list(relative)
        except OSError as exc:
            raise ValueError(
                f"list_dir: cannot list {tree.display(relative)}: {exc.strerror or exc}"
            ) from None
        body = "\n".join(lines) if lines else "(empty directory)"
        body += traversal.note("list_dir")
        return _Facts(
            body,
            "list",
            complete=not traversal.stopped,
            partial_reason=traversal.reason,
            paths=(relative,),
        )

    def _grep(self, args: dict[str, Any]) -> _Facts:
        pattern = self._require_string(args, "pattern")
        raw = args.get("path")
        search = self._resolve(raw if isinstance(raw, str) and raw else ".", must_exist=True)
        # `search.grep` walks with `scandir` and skips every symlink, so a link
        # to a file outside the workspace is never opened or searched.
        result = search_tool.grep(pattern, search, self.cwd, cancelled=self._cancel)
        paths = tuple(
            dict.fromkeys(path for match in result.matches if (path := _match_path(match)))
        )
        return _Facts(
            result.render(pattern),
            "grep",
            complete=result.complete,
            partial_reason=result.stopped or "",
            paths=paths,
        )

    def _bash(self, args: dict[str, Any]) -> _Facts:
        command = self._require_string(args, "command")
        reason = gate_command(command, self.permission_mode)
        if reason is not None:
            raise ValueError(
                f"bash: blocked by permission policy: {reason}. Re-run with "
                "--permission-mode trusted or dangerous to allow."
            )
        self._approve(f"bash: run command: {command}")
        timeout = self.shell_timeout

        self._lifecycle.begin()
        try:
            if self.shell is None:
                result = shell_tool.run_oneshot(
                    command,
                    cwd=self.cwd,
                    mode=self.permission_mode,
                    timeout=timeout,
                    cancelled=self._cancel,
                )
            else:
                # Serialized: `cwd` and `env` are shared files, and two concurrent
                # calls would overwrite each other's state.
                with self.shell.lock:
                    result = shell_tool.persistent_shell(
                        command,
                        cwd=self.cwd,
                        mode=self.permission_mode,
                        state_dir=self.shell.state_dir,
                        timeout=timeout,
                        cancelled=self._cancel,
                    )
            return self._shell_facts(result)
        except BaseException as exc:
            # A run that ended in an exception may have left a child behind.
            # The library hands it back with the error, and the executor owns
            # it from this moment on - the ownership is registered BEFORE the
            # call is finished, so a `close()` in between sees it.
            handle = shell_tool.left_running_of(exc)
            if handle is not None:
                self._lifecycle.own(handle)
                # The stop is confirmed, so the executor keeps nothing: the
                # process is gone and there is nothing to retry.
                self._lifecycle.stop(handle)
            raise
        finally:
            # The slot is given back only now: the result has been turned
            # into the answer, and every process it owned has been
            # registered (and, where it could be, stopped). A call that is
            # "finished" while it still owns a process is a call that
            # `close()` would miss.
            self._lifecycle.end()

    def _shell_facts(self, result: shell_tool.ShellResult) -> _Facts:
        """The answer of one shell call, and the facts beside it.

        A process the library could not stop is OWNED by the executor: it is
        registered before the stop is attempted, and it is given back only
        when the stop was confirmed. The fact that it is still running is
        reported beside the reason the call was partial - the two are
        different facts, and one of them must not swallow the other.
        """
        if result.spawn_failed:
            raise ValueError(f"bash: could not start a shell: {result.spawn_error}")

        reason = ""
        if result.truncated:
            reason = f"the output stopped at the {shell_tool.BASH_OUTPUT_CAP} byte cap"
        elif result.pipe_held:
            reason = "a descendant of the command kept the output pipe open"
        elif result.timed_out:
            reason = f"the command timed out after {result.timeout}s"
        elif result.cancelled:
            reason = "the command was cancelled"
        elif result.capture_failed:
            reason = "the output pipe could not be read"

        if result.left_running is not None:
            handle = result.left_running
            self._lifecycle.own(handle)
            if not self._lifecycle.stop(handle):
                reason = (
                    f"{reason}; a child process could not be stopped"
                    if reason
                    else "a child process could not be stopped"
                )
        return _Facts(
            result.render(),
            "exec",
            complete=not reason,
            partial_reason=reason,
        )

    def close(self) -> bool:
        """Stop everything this executor owns. True when nothing is left.

        A successful close is a promise: the executor owns no process that
        runs any more, and no shell call is in flight. A close that could
        not keep that promise says so, and keeps the processes it owns, so
        that a later attempt can stop them.
        """
        return self._lifecycle.close()

    # -- git -----------------------------------------------------------------

    def _git(self) -> _GitFacade:
        """The one facade for this workspace, discovered on first use.

        Cached on the instance: discovering a repository is a stat walk, and
        every git tool in one conversation asks about the same directory.
        """
        if self._facade is None:
            # No cancel flag HERE. The facade is cached for the whole
            # conversation, so a flag stored on it would be the first call's,
            # and every later call would poll an event nobody sets (review R7).
            # The flag belongs to the CALL and is passed to `run` instead.
            self._facade = _GitFacade.discover(self.cwd)
        return self._facade

    def _git_status(self, _args: dict[str, Any]) -> _Facts:
        return self._run_git(["status", "--short", "--branch"], "status")

    def _git_diff(self, args: dict[str, Any]) -> _Facts:
        cmd = ["diff"]
        if args.get("stat") is True:
            cmd.append("--stat")
        rev = args.get("rev")
        if isinstance(rev, str) and rev:
            _validate_rev(rev, "git_diff")
            cmd.append(rev)
        paths: tuple[str, ...] = ()
        path = args.get("path")
        if isinstance(path, str) and path:
            paths = (_repo_relative(self._resolve(path), self.cwd),)
            cmd.extend(["--", path])
        return self._run_git(cmd, "diff", paths)

    def _git_log(self, _args: dict[str, Any]) -> _Facts:
        return self._run_git(["log", "--oneline", "-n", "30"], "log")

    def _git_show(self, args: dict[str, Any]) -> _Facts:
        rev = args.get("rev")
        ref = rev if isinstance(rev, str) and rev else "HEAD"
        _validate_rev(ref, "git_show")
        return self._run_git(["show", "--stat", ref], "show")

    def _git_blame(self, args: dict[str, Any]) -> _Facts:
        path = self._require_string(args, "path")
        resolved = self._resolve(path)
        return self._run_git(["blame", "--", path], "blame", (_repo_relative(resolved, self.cwd),))

    def _run_git(self, args: list[str], operation: str, paths: tuple[str, ...] = ()) -> _Facts:
        """Every git tool, through the one facade that runs git.

        This used to be its own `subprocess.run`, which meant these tools had
        no deadline, buffered unbounded output, inherited the caller's `GIT_*`
        and ran the user's hooks — none of the guarantees the facade makes.
        There is one way to run git now, and it is not here.

        The cancel flag is THIS call's, handed to the runner for the duration
        of one command: the facade is shared, the flag is not.
        """
        cancel = self._cancel
        if cancel is not None and cancel.is_set():
            # Don't START work that is already cancelled. The runner would kill
            # the child on its first poll, but a fast command can finish before
            # that poll — so a cancelled call could hand back a perfectly good
            # answer, which is a race, not a guarantee. Refusing up front is the
            # guarantee: a cancelled tool does no work.
            raise ValueError(f"git {' '.join(args)} was cancelled")
        try:
            result = self._git().run(*args, cancelled=cancel)
        except GitError as exc:
            raise ValueError(str(exc)) from None
        out = result.stdout
        # `partial`, not `truncated`: a diff cut by the cap and a diff cut
        # because a descendant held the pipe are both prefixes, and handing
        # either back unlabelled claims a completeness this call does not have.
        if result.partial or len(out) > GIT_OUTPUT_CAP:
            # The facade bounded the output while it read the pipe, so the
            # text here is a PREFIX. Saying so is the whole contract: a partial
            # diff handed back without a note reads as the complete change, and
            # the model reviews a change it cannot see all of.
            #
            # The NOTE names the cause it actually had (review R11). Telling a
            # model "the output stopped at 1000000 characters" when a
            # descendant merely left the pipe open sends it narrowing a search
            # that was not too large — a wrong remedy for a real problem.
            # "The cap" covers two ways the text can be a prefix at the limit:
            # the runner stopped at the facade's cap, or THIS function cut an
            # over-long answer at its own. Only the held-pipe case is different
            # in kind, and only then is the size wording wrong.
            hit_a_limit = result.truncated or len(out) > GIT_OUTPUT_CAP
            note = _truncation_note("git", GIT_OUTPUT_CAP) if hit_a_limit else _TRUNCATION_CUT_SHORT
            reason = (
                f"the output stopped at {GIT_OUTPUT_CAP} characters"
                if hit_a_limit
                else "a process this command started kept the output pipe open"
            )
            return _Facts(
                out[:GIT_OUTPUT_CAP] + note,
                operation,
                complete=False,
                partial_reason=reason,
                paths=paths,
            )
        if not out.strip():
            return _Facts("(no output)", operation, paths=paths)
        return _Facts(out, operation, paths=paths)

    # -- skills --------------------------------------------------------------

    def _list_skills(self, _args: dict[str, Any]) -> _Facts:
        return _Facts(skills.list_skills(self.skills), "skills")

    def _read_skill(self, args: dict[str, Any]) -> _Facts:
        return _Facts(skills.read_skill(self.skills, self._require_string(args, "name")), "skill")


# -- pure helpers ------------------------------------------------------------


def _validate(name: str, args: dict[str, Any]) -> None:
    """Check the call against the SAME schema the catalog advertises.

    One source of truth: a tool cannot advertise a constraint it does not
    enforce, and the model is told about a bad argument before anything runs.
    """
    spec = tool_spec(name)
    if spec is None:
        raise ValueError(f"unknown tool: {name}")
    try:
        jsonschema.validate(args, spec.input_schema)
    except jsonschema.ValidationError as exc:
        where = ".".join(str(part) for part in exc.absolute_path) or "input"
        raise ValueError(f"{name}: invalid {where}: {_why(exc)}") from None


def _why(exc: jsonschema.ValidationError) -> str:
    """The reason an argument was refused, without quoting the argument.

    A validator's own message echoes the offending value — `'xx…xx' is too
    long`. That is exactly backwards here: the value is the part that can be a
    megabyte, so quoting it turns the refusal of a large argument into a large
    answer. The reason and the ceiling are what the caller can act on.
    """
    if exc.validator == "maxLength":
        return f"the value is over the {exc.validator_value} character limit"
    if exc.validator == "maxItems":
        return f"the list is over the {exc.validator_value} item limit"
    if exc.validator in {"type", "enum", "required", "additionalProperties", "pattern"}:
        return exc.message
    return exc.message[:200]


#: The footer of a result cut short by something OTHER than the cap — a
#: descendant that outlived the command and kept the output pipe open.
_TRUNCATION_CUT_SHORT = (
    "\n\n[git: PARTIAL — a process this command started kept the output pipe "
    "open after it exited, so the capture stopped early. This is not a size limit "
    "— re-run the command, or redirect its output to a file.]"
)


def _truncation_note(kind: str, limit: int) -> str:
    """The honest footer of a result that was cut at the pipe."""
    return (
        f"\n\n[{kind}: PARTIAL — output stopped at {limit} characters. "
        "Narrow it: `git diff -- <path>`, `--stat`, or a shorter revision range.]"
    )


def _budget_note(kind: str, shown: int, limit: int, extra: str = "") -> str:
    """The honest footer of a bounded result."""
    return (
        f"\n\n[{kind}: PARTIAL — stopped at {shown} (the limit is {limit}). "
        f"{extra}Narrow the path or the pattern.]"
    )


def _int_arg(value: Any, *, default: int, minimum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(minimum, value)


def _cap(content: str) -> str:
    """Bound a result by keeping its HEAD and its TAIL.

    No detection (review R32, final answer). Six rounds tried to recognise a
    producer's footer inside arbitrary text — by marker, then by keyword, then
    by shape, then by block boundary — and every attempt was defeated by a case
    the previous one had not imagined: prose in brackets, stdout containing a
    footer-shaped line, a CRLF ending, a note followed by an exit code. The
    approach was wrong, not the last iteration of it: whoever reads the END of
    a result, a truncation must not take it away.

    So the tail is KEPT, unconditionally. Whatever a tool wrote last — a
    PARTIAL note, an exit code, the last lines of a diff — survives, without
    this function having to know its shape. The head keeps the first
    `RESULT_MAX_CHARS`, the tail keeps `TAIL_CHARS`, and neither depends on the
    other.
    """
    total = len(content)
    if total <= RESULT_MAX_CHARS + TAIL_CHARS:
        return content
    # The two regions must NOT overlap (review R33). Slicing head and tail
    # independently duplicated up to TAIL_CHARS-1 characters of a result that
    # was barely over the limit, and a shorter result would have been emitted
    # twice. The tail therefore starts after the head, always.
    head = content[:RESULT_MAX_CHARS]
    tail_start = max(RESULT_MAX_CHARS, total - TAIL_CHARS)
    tail = content[tail_start:]
    note = TRUNCATION_NOTE.format(total=total, limit=RESULT_MAX_CHARS, tail=len(tail))
    return head + "\n\n" + note + "\n\n\u2026[end of the result]\n" + tail


#: How many characters of the END a capped result keeps. A tool's own notes and
#: its final lines live there, and they are the part a caller acts on.
TAIL_CHARS = 2_000

#: The most a CAPPED result can contain, end to end: the head, the note, the end
#: marker and the tail. Declared rather than left to arithmetic in the contract
#: (review R34): `max_chars` is the HEAD limit, and a consumer sizing transport
#: or storage from it would be short by the annotation. A constant, so
#: `_cap` can be checked against it instead of the two drifting apart.
MAX_RESULT_CHARS = RESULT_MAX_CHARS + TAIL_CHARS + 600


def read_window(text: str, *, offset: int, limit: int, max_chars: int) -> str:
    lines = text.splitlines(keepends=True)
    total = len(lines)
    if offset > max(1, total):
        raise ValueError(f"read_file: offset {offset} is past the end of the file ({total} lines)")
    out: list[str] = []
    chars = 0
    last = offset - 1
    for line in lines[offset - 1 : offset - 1 + limit]:
        n = len(line)
        if chars + n > max_chars and last >= offset:
            break
        out.append(line)
        chars += n
        last += 1
    body = "".join(out)
    if offset == 1 and last >= total:
        return body
    if body and not body.endswith("\n"):
        body += "\n"
    footer = f"[read_file: lines {offset}-{last} of {total}"
    if last < total:
        footer += f"; read on with offset={last + 1}"
    footer += "]"
    return body + footer


#: How one grep match names its file: `path:line: text`. The path may itself
#: contain a colon, so the line number is what anchors the split.
_MATCH = re.compile(r"^(.*?):(\d+):")


def _match_path(match: str) -> str | None:
    """The file a rendered grep match came from, or `None` when it is not one."""
    found = _MATCH.match(match)
    return found.group(1) if found else None


def _repo_relative(resolved: Path, root: Path) -> str:
    """A path as the repository names it: relative to the workspace root."""
    try:
        return resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def resolve_path(
    cwd: Path, raw: str, *, must_exist: bool = False, allow_absolute: bool = True
) -> Path:
    req = Path(raw)
    if not allow_absolute and req.is_absolute():
        raise ValueError(f"absolute paths are not allowed: {raw!r} — use a workspace-relative path")
    if any(part == ".." for part in req.parts):
        raise ValueError(f"path traversal with '..' is not allowed: {raw!r}")
    root = cwd.resolve()
    joined = req.resolve(strict=False) if req.is_absolute() else (cwd / req).resolve(strict=False)
    probe = joined
    while True:
        try:
            real = probe.resolve(strict=True)
            break
        except FileNotFoundError:
            if probe == probe.parent:
                raise ValueError(f"path escapes the workspace: {raw!r}") from None
            probe = probe.parent
    try:
        real.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes the workspace root: {raw!r}") from exc
    if must_exist and not joined.exists():
        raise FileNotFoundError(f"{joined}")
    return joined


def _validate_rev(rev: str, tool: str) -> None:
    if not rev or rev.startswith("-") or not re.fullmatch(r"[A-Za-z0-9._/\-~^]+", rev):
        raise ValueError(f"{tool}: invalid rev (allowed: alphanumerics and . _ - / ~ ^)")


def _prompt_approval(description: str) -> bool:
    print(f"[approval required] {description} — allow? [y/N] ", file=sys.stderr, end="", flush=True)
    try:
        answer = sys.stdin.readline()
    except Exception:
        return False
    return answer.strip() in {"y", "Y"}
