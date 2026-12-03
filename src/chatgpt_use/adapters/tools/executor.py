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
import re
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from ...domain.enums import PermissionMode
from ...domain.packets import ToolResult
from . import filesystem, skills
from . import search as search_tool
from . import shell as shell_tool
from .catalog import RESULT_MAX_CHARS, TRUNCATION_NOTE, tool_spec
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


class ApprovalDenied(RuntimeError):
    pass


@dataclass(slots=True)
class _ShellSession:
    state_dir: Path
    timeout_secs: int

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
    ) -> ToolExecutor:
        return cls(
            cwd=cwd,
            permission_mode=permission_mode,
            auto_approve=auto_approve,
            skills=skills or SkillRoots(),
            shell=_ShellSession(state_dir=state_dir, timeout_secs=bash_timeout),
            shell_timeout=bash_timeout,
        )

    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> ToolResult:
        try:
            content = self._dispatch(name, arguments)
            return ToolResult(id=call_id, ok=True, content=_cap(content))
        except ApprovalDenied as exc:
            return ToolResult(id=call_id, ok=False, content=str(exc))
        except Exception as exc:  # tool errors become tool results
            return ToolResult(id=call_id, ok=False, content=str(exc))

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
        size = len(content.encode("utf-8"))
        self._approve(f"write_file: overwrite/create {str(path)!r} ({size} bytes)")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return f"written: {path}"

    def _edit_file(self, args: dict[str, Any]) -> str:
        raw_path = self._require_string(args, "path")
        old = self._require_string(args, "old_string")
        new = self._require_string(args, "new_string")
        path = self._resolve(raw_path, must_exist=True)
        text = path.read_text(encoding="utf-8")
        count = text.count(old)
        if count == 0:
            raise ValueError(f"edit_file: old_string not found in {path}")
        if count > 1:
            raise ValueError(
                f"edit_file: old_string matches {count} times in {path} — include more "
                "context to make it unique"
            )
        self._approve(f"edit_file: 1 replacement in {str(path)!r}")
        path.write_text(text.replace(old, new, 1), encoding="utf-8")
        return f"edited {path} (1 replacement)"

    def _list_dir(self, args: dict[str, Any]) -> str:
        raw = args.get("path")
        path = self._resolve(raw if isinstance(raw, str) and raw else ".", must_exist=True)
        if not path.is_dir():
            raise ValueError(f"list_dir: not a directory: {path}")
        # The budget bounds the WALK, not only the printed lines: the old
        # shape sorted the whole tree and then sliced it.
        lines, stopped = filesystem.walk_entries(path)
        body = "\n".join(lines) if lines else "(empty directory)"
        if stopped:
            body += _budget_note(
                "list_dir", len(lines), filesystem.LIST_MAX_ENTRIES, "Symlinks are shown with @. "
            )
        return body

    def _grep(self, args: dict[str, Any]) -> str:
        pattern = self._require_string(args, "pattern")
        raw = args.get("path")
        search = self._resolve(raw if isinstance(raw, str) and raw else ".", must_exist=True)
        # `search.grep` walks with `scandir` and skips every symlink, so a link
        # to a file outside the workspace is never opened or searched.
        return search_tool.grep(pattern, search, self.cwd).render(pattern)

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
                cancelled=self.cancelled,
            )
        else:
            result = shell_tool.persistent_shell(
                command,
                cwd=self.cwd,
                mode=self.permission_mode,
                state_dir=self.shell.state_dir,
                timeout=timeout,
                cancelled=self.cancelled,
            )
        return result.render()

    # -- git -----------------------------------------------------------------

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
        # A fixed argv: the revision was validated, and nothing is interpolated
        # into a shell.
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(self.cwd), *args],  # noqa: S607 - git from PATH
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            name = args[0] if args else "git"
            raise ValueError(f"git {name} failed: {detail}")
        out = proc.stdout
        if not out.strip():
            out = "(no output)"
        if len(out) > GIT_OUTPUT_CAP:
            out = out[:GIT_OUTPUT_CAP] + "\n…(truncated)"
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
        raise ValueError(f"{name}: invalid {where}: {exc.message}") from exc


def _budget_note(kind: str, shown: int, limit: int, extra: str = "") -> str:
    """The honest footer of a bounded result."""
    return (
        f"\n\n[{kind} stopped at {shown} (the limit is {limit}); the result is PARTIAL. "
        f"{extra}Narrow the path or the pattern.]"
    )


def _int_arg(value: Any, *, default: int, minimum: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(minimum, value)


def _cap(content: str) -> str:
    total = len(content)
    if total <= RESULT_MAX_CHARS:
        return content
    cut = content[:RESULT_MAX_CHARS]
    return cut + "\n" + TRUNCATION_NOTE.format(total=total, limit=RESULT_MAX_CHARS)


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
