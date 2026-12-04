"""Local tool execution: the facade the agent loop and remote MCP call.

This is the dispatcher, not the implementation. Each family lives in its own
module — `filesystem` (read/write/edit/list), `search` (grep on ripgrep),
`shell`, `skills`, and `adapters/git` for git — and this class wires them to one
workspace, one permission mode and one approval decision.

It knows the domain (ToolSpec/ToolResult shapes are domain packets) and nothing
else from the project: no application, no CLI, no browser, no other adapters.

Paths are confined to a workspace root. Shell commands are gated by the frozen
permission policy. Results are capped at the contract's limit.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import re
import stat
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from ...domain.enums import PermissionMode
from ...domain.packets import ToolResult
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
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for name in ("cwd", "env"):
            with contextlib.suppress(FileNotFoundError):
                (self.state_dir / name).unlink()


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
    ) -> ToolResult:
        """Run one tool call.

        `cancelled` is the caller's flag for THIS call. It reaches the shell,
        git and grep, which poll it and kill their process groups — a remote
        client that cancels a long `bash` must stop the child, not just the
        wait (review P1.3).
        """
        token = _CALL_CANCEL.set(cancelled) if cancelled is not None else None
        try:
            content = self._dispatch(name, arguments)
            return ToolResult(id=call_id, ok=True, content=_cap(content))
        except ApprovalDenied as exc:
            return ToolResult(id=call_id, ok=False, content=str(exc))
        except Exception as exc:  # tool errors become tool results
            return ToolResult(id=call_id, ok=False, content=str(exc))
        finally:
            if token is not None:
                _CALL_CANCEL.reset(token)

    # -- dispatch ------------------------------------------------------------

    def _dispatch(self, name: str, args: dict[str, Any]) -> str:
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

    def _read_file(self, args: dict[str, Any]) -> str:
        path = self._resolve(self._require_string(args, "path"), must_exist=True)
        offset = _int_arg(args.get("offset"), default=1, minimum=1)
        limit = _int_arg(args.get("limit"), default=filesystem.READ_WINDOW_LINES, minimum=1)
        limit = min(limit, filesystem.READ_MAX_LINES)
        # Streamed: only the requested window is read, so a huge file costs the
        # window and not the file.
        return filesystem.read_window_streaming(
            path, offset=offset, limit=limit, max_chars=filesystem.READ_MAX_CHARS
        )

    def _write_file(self, args: dict[str, Any]) -> str:
        raw_path = self._require_string(args, "path")
        content = self._require_string(args, "content")
        path = self._resolve(raw_path)
        data = content.encode("utf-8")
        if len(data) > WRITE_MAX_BYTES:
            raise ValueError(
                f"write_file: {len(data)} bytes is over the {WRITE_MAX_BYTES} byte limit"
            )
        self._approve(f"write_file: overwrite/create {str(path)!r} ({len(data)} bytes)")
        # Component by component, relative to verified descriptors: a
        # `mkdir(parents=True)` walks the PATH, so a component swapped for a
        # symlink after `resolve_path` would create the directory OUTSIDE the
        # workspace, and the write's later refusal would not undo it (review P2).
        filesystem.ensure_directory(path.parent)
        _atomic_write(path, data)
        return f"written: {path}"

    def _edit_file(self, args: dict[str, Any]) -> str:
        plain_path = self._require_string(args, "path")
        old = self._require_string(args, "old_string")
        new = self._require_string(args, "new_string")
        # The size of the two patterns is the schema's job (`maxLength` in
        # `catalog.ARG_LIMITS`, applied by `_validate` before this runs). The
        # FILE size is not a schema question, so it is checked here.
        path = self._resolve(plain_path, must_exist=True)
        # Read through a VERIFIED descriptor (review P3): a `path.stat()` and a
        # `path.read_text()` are two separate path walks, so a component
        # swapped between them made the size check describe one file and the
        # read return another — possibly one outside the workspace.
        text, identity = _read_verified(path, limit=EDIT_MAX_BYTES, tool="edit_file")
        count = text.count(old)
        if count == 0:
            raise ValueError(f"edit_file: old_string not found in {path}")
        if count > 1:
            raise ValueError(
                f"edit_file: old_string matches {count} times in {path} — include more "
                "context to make it unique"
            )
        self._approve(f"edit_file: 1 replacement in {str(path)!r}")
        # The IDENTITY the text was read from travels with the write (review
        # R14): reading and replacing are two opens of the same NAME, so
        # without this the edit computed from file A could be renamed over a
        # file B that took the name in between. `_atomic_write` refuses rather
        # than overwriting something this call did not read.
        _atomic_write(path, text.replace(old, new, 1).encode("utf-8"), expect=identity)
        return f"edited {path} (1 replacement)"

    def _list_dir(self, args: dict[str, Any]) -> str:
        raw = args.get("path")
        path = self._resolve(raw if isinstance(raw, str) and raw else ".", must_exist=True)
        if not path.is_dir():
            raise ValueError(f"list_dir: not a directory: {path}")
        # The budget bounds the WALK, not only the printed lines: the old
        # shape sorted the whole tree and then sliced it.
        lines, traversal = filesystem.walk_entries(path)
        body = "\n".join(lines) if lines else "(empty directory)"
        body += traversal.note("list_dir")
        return body

    def _grep(self, args: dict[str, Any]) -> str:
        pattern = self._require_string(args, "pattern")
        raw = args.get("path")
        search = self._resolve(raw if isinstance(raw, str) and raw else ".", must_exist=True)
        # `search.grep` walks with `scandir` and skips every symlink, so a link
        # to a file outside the workspace is never opened or searched.
        return search_tool.grep(pattern, search, self.cwd, cancelled=self._cancel).render(pattern)

    def _bash(self, args: dict[str, Any]) -> str:
        command = self._require_string(args, "command")
        reason = gate_command(command, self.permission_mode)
        if reason is not None:
            raise ValueError(
                f"bash: blocked by permission policy: {reason}. Re-run with "
                "--permission-mode trusted or dangerous to allow."
            )
        self._approve(f"bash: run command: {command}")
        timeout = self.shell_timeout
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
        return result.render()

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

    def _git_status(self, _args: dict[str, Any]) -> str:
        return self._run_git(["status", "--short", "--branch"])

    def _git_diff(self, args: dict[str, Any]) -> str:
        cmd = ["diff"]
        if args.get("stat") is True:
            cmd.append("--stat")
        rev = args.get("rev")
        if isinstance(rev, str) and rev:
            _validate_rev(rev, "git_diff")
            cmd.append(rev)
        path = args.get("path")
        if isinstance(path, str) and path:
            self._resolve(path)
            cmd.extend(["--", path])
        return self._run_git(cmd)

    def _git_log(self, _args: dict[str, Any]) -> str:
        return self._run_git(["log", "--oneline", "-n", "30"])

    def _git_show(self, args: dict[str, Any]) -> str:
        rev = args.get("rev")
        ref = rev if isinstance(rev, str) and rev else "HEAD"
        _validate_rev(ref, "git_show")
        return self._run_git(["show", "--stat", ref])

    def _git_blame(self, args: dict[str, Any]) -> str:
        path = self._require_string(args, "path")
        self._resolve(path)
        return self._run_git(["blame", "--", path])

    def _run_git(self, args: list[str]) -> str:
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
            return out[:GIT_OUTPUT_CAP] + note
        if not out.strip():
            return "(no output)"
        return out

    # -- skills --------------------------------------------------------------

    def _list_skills(self, _args: dict[str, Any]) -> str:
        return skills.list_skills(self.skills)

    def _read_skill(self, args: dict[str, Any]) -> str:
        return skills.read_skill(self.skills, self._require_string(args, "name"))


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


def _atomic_write(path: Path, data: bytes, *, expect: tuple[int, int] | None = None) -> None:
    """Write through a temp file and rename, so a failure leaves the old file.

    A half-written source file is worse than a refused write: the caller's next
    read sees a file that no longer parses, and nothing says why.

    The MODE of an existing file is preserved. `mkstemp` creates its file 0600
    by design, so replacing a script or a private key silently dropped its
    permissions: observed, a 0755 file became 0600 after one `edit_file`, and
    the next run of it failed with "permission denied" for no visible reason.
    A new file keeps `mkstemp`'s 0600 and is then relaxed to what `umask`
    would have given it, so a plain `write_file` still behaves like `open()`.

    Every step is DIRFD-RELATIVE and it FAILS CLOSED (reviews P2.3 and R7).
    `resolve_path` checks a path and returns a `Path`; a process that can
    write to the workspace can then swap a component for a symlink between the
    check and the write, and a path-based `replace` would follow it. So the
    parent is reached by opening every component RELATIVE to the one above it,
    with `O_NOFOLLOW` (`filesystem.open_beneath`), and the temp file, its mode and the
    rename are all named relative to that final descriptor.

    An earlier version caught the error from opening the parent and carried on
    with path-based operations. That was the bug: `O_NOFOLLOW` refusing a
    swapped-in symlink produced EXACTLY the OSError that triggered the
    path-based fallback, so the race the hardening exists to stop silently
    re-enabled the unsafe path. There is no fallback now — a parent that cannot
    be opened safely is a refused write.
    """
    # `Path("a/.").name` is empty, and the rename needs a real name, so the
    # path is normalised first. This is a NAME fix, not a check: the same
    # directory, spelled so the relative operations work.
    path = Path(os.path.normpath(path))
    dir_fd = filesystem.open_beneath(path.parent)
    # The descriptor is closed HERE, not inside the body (review R18): a refusal
    # during verification, or a failure before the temp file exists, would
    # otherwise leave every failed call holding a directory descriptor until the
    # process ran out of them.
    try:
        # Held from the first stat to the rename (review R17): see `_WRITE_LOCK`.
        with _WRITE_LOCK:
            _write_locked(path, data, expect, dir_fd)
    finally:
        os.close(dir_fd)


def _write_locked(path: Path, data: bytes, expect: tuple[int, int] | None, dir_fd: int) -> None:
    """The body of `_atomic_write`, with the directory descriptor already open.

    Split out only so the lock has a clean scope: every exit from here, including
    a refusal, releases it. The DESCRIPTOR is the caller's to close — it is
    opened before this function and closed in a `finally` around it, so no early
    return or raise here can leak it.
    """
    mode: int | None = None
    with contextlib.suppress(OSError):
        # Relative to the directory just opened, so the mode that is
        # preserved is the file the rename will actually replace.
        current = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
        mode = stat.S_IMODE(current.st_mode)
        if expect is not None and (current.st_dev, current.st_ino) != expect:
            # Somebody put a DIFFERENT file under this name since it was
            # read. Renaming over it would destroy a file this call never
            # saw, so it is refused instead (review R14).
            raise ValueError(
                f"{path} changed since it was read; refusing to replace a file "
                "this edit did not see"
            )
    # `O_EXCL|O_CREAT` by hand rather than `mkstemp`: `mkstemp` names its
    # file by PATH, which is the one thing this function may not do.
    temp_name = f".cgu-write-{os.urandom(12).hex()}"
    handle = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
    # From here the temp name is this call's alone: the lock is held, so no
    # other write in this process can move a file onto it, and cleanup can
    # therefore unlink it without asking whose it is (review R17).
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            # `fchmod` takes the DESCRIPTOR: the mode is set on the file
            # that was just written, not on a name somebody may re-point.
            os.fchmod(stream.fileno(), mode if mode is not None else 0o666 & ~_UMASK)
            os.fsync(stream.fileno())
        if expect is None:
            # A plain create/overwrite: nothing was read first, so there is
            # no identity to protect. Both names are relative to the SAME
            # descriptor, so the rename cannot be redirected by a changed
            # path component.
            os.rename(temp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            _replace_holding_lock(temp_name, path.name, dir_fd, expect, path)
    except BaseException:
        # The temp name is this call's alone while the lock is held, so an
        # unconditional unlink is safe here: nobody else can have moved a
        # file onto it.
        with contextlib.suppress(OSError):
            os.unlink(temp_name, dir_fd=dir_fd)
        raise


#: The directory lock held across "verify the target, then rename onto it".
#:
#: Two reviews (R15, R16) took this apart: a stat and a syscall are separate, so
#: no amount of re-checking makes an inode-conditional replace atomic. Review
#: R17 named the two ways that fails — a writer can land between the last stat
#: and the rename, or between the ownership stat and the unlink — and its own
#: suggested fix was the right one: `synchronization shared by all writers`.
#:
#: So there is a lock instead of a cleverer syscall sequence, and the exchange
#: and rollback machinery is GONE rather than patched again. Every write in this
#: process takes this lock for the whole verify-and-rename, so two of our own
#: edits can no longer interleave.
#:
#: WHAT THIS DOES NOT DO (review R18): an external process can still replace the
#: target between the check and the rename, and that rename would destroy its
#: file. The lock is a `threading.Lock`, so it means nothing to another process,
#: and no syscall sequence available here makes an inode-conditional rename
#: atomic. The precise claim is therefore:
#:
#: - no interleaving among THIS process's writes;
#: - a conflict is DETECTED only when the other file was already in place at
#:   verification time — a write that lands in the check-to-rename window is not
#:   detected, and its file is lost.
#:
#: That residual window is real and is stated rather than papered over. Closing
#: it needs the other writer's cooperation (an `flock` both sides honour), which
#: is not something this tool can require of an arbitrary editor.
#:
#: A `threading.Lock`, not a file lock: the tools run on threads of one server
#: (the local agent loop and the remote MCP server both), and a file lock would
#: add a second failure mode (stale locks) to buy protection against a
#: hypothetical other process this tool cannot cooperate with anyway.
_WRITE_LOCK = threading.Lock()


def _replace_holding_lock(
    temp_name: str,
    name: str,
    dir_fd: int,
    expect: tuple[int, int],
    path: Path,
) -> None:
    """Rename `temp_name` onto `name` only while it is still the file `expect` names.

    Called with `_WRITE_LOCK` already held, which is what makes the stat and
    the rename one step as far as this process is concerned: no other edit here
    can slip between them.
    """
    current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != expect:
        raise ValueError(
            f"{path} changed since it was read; refusing to replace a file this edit did not see"
        )
    os.rename(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def _read_verified(path: Path, *, limit: int, tool: str) -> tuple[str, tuple[int, int]]:
    """Read a file through ONE verified descriptor, refusing what is too big.

    The size limit and the content come from the same descriptor, so a swap
    between the check and the read cannot make them describe different files —
    and the descriptor was opened relative to a verified parent, so no
    component of the path can have been re-pointed (review P3).
    """
    try:
        handle = filesystem.open_file_beneath(path, os.O_RDONLY)
    except OSError as exc:
        raise ValueError(f"{tool}: cannot open {path.name}: {exc.strerror or exc}") from None
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_size > limit:
            raise ValueError(f"{tool}: {path} is {info.st_size} bytes, over the {limit} limit")
        data = stream.read(limit + 1)
    if len(data) > limit:
        # The file GREW between the fstat and the read; the limit still holds.
        raise ValueError(f"{tool}: {path} grew past the {limit} byte limit while being read")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{tool}: {path} is not valid UTF-8 text") from exc
    # (device, inode): what a later write compares against, so "the file this
    # text came from" is a fact rather than a name that can be re-pointed.
    return text, (info.st_dev, info.st_ino)


def _current_umask() -> int:
    """The process umask, read without leaving it changed."""
    mask = os.umask(0)
    os.umask(mask)
    return mask


_UMASK = _current_umask()


def _cap(content: str) -> str:
    """Bound a result, and keep any PARTIAL footer it already carries.

    A generic "output was cut" note does not replace a SPECIFIC one (review
    R23): a listing whose last line says WHICH skill could not be read loses
    exactly that line when the cap keeps only the beginning, so the caller is
    told the list is short without being told why — or that a skill is missing
    at all. The footer's space is reserved before the cut, so the specific
    warning survives next to the generic one.
    """
    total = len(content)
    if total <= RESULT_MAX_CHARS:
        return content
    note = "\n" + TRUNCATION_NOTE.format(total=total, limit=RESULT_MAX_CHARS)
    # The CONTENT cut stays at exactly RESULT_MAX_CHARS: the note promises
    # "showing the first N", and shortening the prefix would make that promise a
    # lie. What is bounded instead is the FOOTER (review R24): reserving its
    # space was not enough when the footer itself was bigger than the cap,
    # because `max(0, budget)` stopped a negative slice but still appended the
    # whole thing. A footer may take at most PARTIAL_FOOTER_MAX, and it is CUT
    # rather than dropped — a shorter warning that still says PARTIAL is worth
    # more than a perfect one nobody receives.
    footer = _partial_footer(content)[:PARTIAL_FOOTER_MAX]
    cut = content[:RESULT_MAX_CHARS]
    return cut + (("\n" + footer) if footer else "") + note


#: The most of a result a trailing PARTIAL footer may occupy, on top of the cap.
#: A fixed bound, so "the result is capped" stays a checkable claim.
PARTIAL_FOOTER_MAX = 2_000


def _partial_footer(content: str) -> str:
    """The trailing STATUS footer of a result, if it ends with one.

    A footer is now a single, machine-recognisable shape: `[<kind>: PARTIAL —
    …]` or `[<kind>: FAILED — …]`, which is what `Traversal.note()` writes and
    what this module's own `_truncation_note`/`_budget_note`/
    `_TRUNCATION_CUT_SHORT` were changed to write. They used to spell their own
    sentences, so every round found another one to add to a list (reviews R25,
    R26) — and the last attempt matched a KEYWORD, which would have claimed any
    trailing bracket containing the word "PARTIAL" (review R27).

    Matching the structure, with one shared vocabulary from the producers, is
    the property that stays true without a list to maintain: prose in brackets
    says something, a status footer announces itself.
    """
    # Scanned from the END backwards, and it does NOT have to be the very last
    # block (review R30): the shell renders `[bash: PARTIAL — …]` and then
    # `[exit code: N]` after it, so demanding the absolute tail lost the footer
    # the shell had just written. Any footer-shaped block in the trailing region
    # is the one to keep.
    for match in reversed(list(_FOOTER_SHAPE.finditer(content))):
        # THREE conditions, because two were not enough (review R31):
        #
        # 1. it must be its OWN BLOCK — preceded by a blank line or the start of
        #    the result. This is what separates a producer's footer from stdout
        #    that merely contains a similar sentence: everything a producer
        #    writes is appended with a leading "\n\n" or "\n".
        # 2. it must be near the end.
        # 3. and nothing that claimed to be a footer earlier in the result is
        #    preferred over this one — the LAST such block wins, which is why the
        #    search runs backwards.
        if not _is_block_start(content, match.start()):
            continue
        if len(content) - match.end() > _FOOTER_TRAILING_SLACK:
            break
        return match.group(0)
    return ""


def _is_block_start(content: str, start: int) -> bool:
    """Does a footer begin a block, rather than sit inside a line of output?"""
    if start == 0:
        return True
    before = content[:start]
    return before.endswith("\n\n") or (before.endswith("\n") and not before.endswith("\n\n"))


#: The one footer shape: a KIND, a colon, a status word, and a reason. A kind is
#: an identifier, not a sentence (review R28): allowing any characters let
#: `[Explanation: PARTIAL — these are above]` through. Anchored to the whole block.
#: The reason is bounded, so a pathological result cannot make the match expensive.
_FOOTER_SHAPE = re.compile(
    r"^\[[a-z][a-z_]{0,31}: (?:PARTIAL|FAILED) — .{1,4000}?\]$", re.DOTALL | re.MULTILINE
)

#: How far after a footer the result may still end for it to count as trailing.
#: The shell appends `[exit code: N]`; nothing legitimate follows a footer by
#: more than a short line or two.
_FOOTER_TRAILING_SLACK = 200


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
