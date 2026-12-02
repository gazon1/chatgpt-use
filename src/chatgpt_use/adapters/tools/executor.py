"""Local tool execution: the hands of the agent loop and remote MCP.

This adapter owns filesystem, grep, git, shell, and skill tools. It knows the
domain (ToolSpec/ToolResult shapes are domain packets) and nothing else from the
project: no application, no CLI, no browser, no other adapters.

Paths are confined to a workspace root. Shell commands are gated by the frozen
permission policy. Results are capped at the contract's limit.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

from ...domain.enums import PermissionMode
from ...domain.packets import ToolResult
from .catalog import RESULT_MAX_CHARS, TRUNCATION_NOTE, tool_spec
from .policy import filtered_env, gate_command

__all__ = [
    "ApprovalDenied",
    "SkillRoots",
    "ToolExecutor",
    "parse_skill_frontmatter",
    "read_window",
    "resolve_path",
]

READ_WINDOW_LINES = 600
READ_MAX_LINES = 2000
READ_MAX_CHARS = 30_000
GIT_OUTPUT_CAP = 20_000

#: How many directory entries `list_dir` will enumerate before it stops.
LIST_MAX_ENTRIES = 5_000
#: How many files `grep` will open before it stops looking.
GREP_MAX_FILES = 2_000
#: How many bytes of one file `grep` will read (it does not stream the rest).
GREP_MAX_FILE_BYTES = 4_000_000
#: How many matching lines `grep` will collect.
GREP_MAX_MATCHES = 1_000
#: How much of one SKILL.md is returned; instructions are prose, not a payload.
SKILL_MD_MAX_CHARS = 100_000
#: How many files one skill listing names.
SKILL_MAX_FILES = 500


class ApprovalDenied(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class SkillRoots:
    """Where skill discovery looks.

    `disabled` means `list_skills`/`read_skill` report discovery disabled.
    `path=None` means the conventional `~/.claude/skills` root.
    """

    path: Path | None = None
    disabled: bool = False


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
        text = path.read_text(encoding="utf-8")
        offset = _int_arg(args.get("offset"), default=1, minimum=1)
        limit = _int_arg(args.get("limit"), default=READ_WINDOW_LINES, minimum=1)
        limit = min(limit, READ_MAX_LINES)
        return read_window(text, offset=offset, limit=limit, max_chars=READ_MAX_CHARS)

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
        lines: list[str] = []
        for child in sorted(path.rglob("*"), key=lambda p: p.relative_to(path).as_posix()):
            rel = child.relative_to(path).as_posix()
            if not rel or rel == ".":
                continue
            lines.append(f"{rel}/" if child.is_dir() else rel)
            if len(lines) >= LIST_MAX_ENTRIES:
                break
        body = "\n".join(lines) if lines else "(empty directory)"
        if len(lines) >= LIST_MAX_ENTRIES:
            body += _budget_note("list_dir", len(lines), LIST_MAX_ENTRIES)
        return body

    def _grep(self, args: dict[str, Any]) -> str:
        pattern = self._require_string(args, "pattern")
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"grep: invalid regex {pattern!r}: {exc}") from exc
        raw = args.get("path")
        search = self._resolve(raw if isinstance(raw, str) and raw else ".", must_exist=True)
        found = (
            [search] if search.is_file() else sorted(p for p in search.rglob("*") if p.is_file())
        )
        files = found[:GREP_MAX_FILES]
        matches: list[str] = []
        for file_path in files:
            try:
                with file_path.open("rb") as handle:
                    data = handle.read(GREP_MAX_FILE_BYTES)
            except OSError:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                continue
            rel = file_path.relative_to(self.cwd).as_posix()
            for line_no, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    matches.append(f"{rel}:{line_no}: {line}")
                    if len(matches) >= GREP_MAX_MATCHES:
                        break
            if len(matches) >= GREP_MAX_MATCHES:
                break
        body = "\n".join(matches) if matches else f"(no matches for {pattern!r})"
        if len(matches) >= GREP_MAX_MATCHES:
            body += _budget_note("grep", len(matches), GREP_MAX_MATCHES)
        elif len(found) > GREP_MAX_FILES:
            body += _budget_note(
                "grep", len(files), GREP_MAX_FILES, f"{len(found) - len(files)} files not read. "
            )
        return body

    def _bash(self, args: dict[str, Any]) -> str:
        command = self._require_string(args, "command")
        reason = gate_command(command, self.permission_mode)
        if reason is not None:
            raise ValueError(
                f"bash: blocked by permission policy: {reason}. Re-run with "
                "--permission-mode trusted or dangerous to allow."
            )
        self._approve(f"bash: run command: {command}")
        if self.shell is None:
            return run_oneshot(command, cwd=self.cwd, mode=self.permission_mode)
        return run_persistent(command, cwd=self.cwd, mode=self.permission_mode, session=self.shell)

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

    def _skills_dir(self) -> Path | None:
        if self.skills.disabled:
            return None
        if self.skills.path is not None:
            return self.skills.path
        home = Path(os.environ.get("HOME") or str(Path.home()))
        return home / ".claude" / "skills"

    def _list_skills(self, _args: dict[str, Any]) -> str:
        root = self._skills_dir()
        if root is None:
            raise ValueError('skill discovery is disabled on this server (--skills-dir "").')
        try:
            entries = list(root.iterdir())
        except OSError as exc:
            raise ValueError(f"list_skills: cannot read skills dir {root}: {exc}") from exc
        skills: list[tuple[str, str]] = []
        for entry in entries:
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                head = skill_md.read_text(encoding="utf-8", errors="replace")[:4096]
            except OSError:
                continue
            name, desc = parse_skill_frontmatter(head, entry.name)
            skills.append((name, desc))
        if not skills:
            return f"(no skills found under {root})"
        skills.sort(key=lambda item: item[0])
        lines = [
            f"{len(skills)} skills available (call read_skill <name> to learn how to use one):",
            "",
        ]
        lines.extend(f"- {name}: {desc}" for name, desc in skills)
        return "\n".join(lines)

    def _read_skill(self, args: dict[str, Any]) -> str:
        root = self._skills_dir()
        if root is None:
            raise ValueError('skill discovery is disabled on this server (--skills-dir "").')
        name = self._require_string(args, "name")
        if "/" in name or "\\" in name or ".." in name:
            raise ValueError(f"read_skill: invalid skill name {name!r}")
        skill_root = root / name
        skill_md = skill_root / "SKILL.md"
        if not skill_md.is_file():
            raise ValueError(
                f"read_skill: no skill named {name!r} (no {skill_md}). "
                "Use list_skills to see what's available."
            )
        # A skill directory that is a symlink could point anywhere; a read
        # boundary that lets it would make the skill root an unrestricted
        # reader. Checked after existence, so a missing skill still says so.
        if not _within(root.resolve(), skill_root):
            raise ValueError(f"read_skill: {name!r} resolves outside the skills directory")
        content = skill_md.read_text(encoding="utf-8", errors="replace")[:SKILL_MD_MAX_CHARS]
        files: list[str] = []
        if skill_root.is_dir():
            for file_path in sorted(skill_root.rglob("*")):
                if len(files) >= SKILL_MAX_FILES:
                    break
                # A link inside the skill that leaves it is not a skill file.
                if file_path.is_file() and _within(skill_root.resolve(), file_path):
                    files.append(file_path.relative_to(skill_root).as_posix())
        files_block = "\n".join(f"- {item}" for item in files)
        return (
            f"# skill: {name}\n"
            f"# location: {skill_root}\n\n"
            f"## SKILL.md\n{content}\n\n"
            f"## files in this skill ({len(files)} total)\n{files_block}\n\n"
            "To use this skill, run the relevant commands with the bash tool "
            f"(paths above are relative to {skill_root})."
        )


# -- pure helpers ------------------------------------------------------------


def _within(root: Path, candidate: Path) -> bool:
    """Does `candidate` resolve to somewhere under `root`?

    A broken link, a link out of the tree and an unreadable path all answer
    no: the safe direction for a read boundary.
    """
    try:
        return candidate.resolve(strict=True).is_relative_to(root)
    except (OSError, RuntimeError):
        return False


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


def parse_skill_frontmatter(text: str, fallback_name: str) -> tuple[str, str]:
    name = fallback_name
    desc = ""
    stripped = text.lstrip()
    if stripped.startswith("---"):
        rest = stripped[3:]
        end = rest.find("\n---")
        if end != -1:
            block = rest[:end]
            for line in block.splitlines():
                if line.startswith("name:"):
                    name = line.split(":", 1)[1].strip().strip('"').strip("'")
                elif line.startswith("description:"):
                    desc = line.split(":", 1)[1].strip().strip('"').strip("'")
    return name, desc


def _prompt_approval(description: str) -> bool:
    print(f"[approval required] {description} — allow? [y/N] ", file=sys.stderr, end="", flush=True)
    try:
        answer = sys.stdin.readline()
    except Exception:
        return False
    return answer.strip() in {"y", "Y"}


# -- shell -------------------------------------------------------------------


def _format_output(stdout: str, stderr: str, exit_code: int, note: str | None = None) -> str:
    out = ""
    if note:
        out += note + "\n"
    if stdout:
        out += stdout
    if stderr:
        if out and not out.endswith("\n"):
            out += "\n"
        out += "[stderr]\n" + stderr
    if exit_code != 0:
        out += f"\n[exit code: {exit_code}]"
    return out or "(no output)"


def run_oneshot(command: str, *, cwd: Path, mode: PermissionMode) -> str:
    env = filtered_env(mode)
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if env is not None:
        kwargs["env"] = env
    # The shell tool IS a shell, on purpose: `command` is the model's command,
    # already gated by the permission policy, and never a path we build.
    if os.name == "nt":
        proc = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                command,
            ],
            check=False,
            **kwargs,
        )
    else:
        proc = subprocess.run(["sh", "-c", command], check=False, **kwargs)  # noqa: S603, S607
    return _format_output(proc.stdout, proc.stderr, proc.returncode)


def run_persistent(command: str, *, cwd: Path, mode: PermissionMode, session: _ShellSession) -> str:
    if os.name == "nt":
        return _run_persistent_windows(command, cwd=cwd, mode=mode, session=session)
    return _run_persistent_posix(command, cwd=cwd, mode=mode, session=session)


def _run_persistent_posix(
    command: str, *, cwd: Path, mode: PermissionMode, session: _ShellSession
) -> str:
    state = session.state_dir
    cwd_file = state / "cwd"
    env_file = state / "env"
    out_file = state / "out"
    err_file = state / "err"
    for p in (out_file, err_file):
        with contextlib.suppress(FileNotFoundError):
            p.unlink()

    def q(path: Path) -> str:
        return "'" + str(path).replace("'", "'\\''") + "'"

    script = (
        f'__d="$(cat {q(cwd_file)} 2>/dev/null)"\n'
        f'if [ -d "$__d" ]; then cd "$__d"; else cd {q(cwd)}; fi\n'
        f"[ -f {q(env_file)} ] && . {q(env_file)} 2>/dev/null\n"
        "{\n"
        f"{command}\n"
        f"}} > {q(out_file)} 2> {q(err_file)}\n"
        "__rc=$?\n"
        f"pwd > {q(cwd_file)} 2>/dev/null\n"
        f"export -p > {q(env_file)} 2>/dev/null\n"
        "exit $__rc\n"
    )
    env = filtered_env(mode)
    kwargs: dict[str, Any] = {"cwd": str(cwd)}
    if env is not None:
        kwargs["env"] = env
    proc = subprocess.Popen(["sh", "-c", script], **kwargs)  # noqa: S603, S607
    timed_out = False
    if session.timeout_secs <= 0:
        exit_code = proc.wait()
    else:
        deadline = time.monotonic() + session.timeout_secs
        while True:
            rc = proc.poll()
            if rc is not None:
                exit_code = rc
                break
            if time.monotonic() >= deadline:
                proc.kill()
                proc.wait()
                timed_out = True
                exit_code = -1
                break
            time.sleep(0.1)
    stdout = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else ""
    stderr = err_file.read_text(encoding="utf-8", errors="replace") if err_file.exists() else ""
    note = (
        f"[timed out after {session.timeout_secs}s — process killed; output is partial]"
        if timed_out
        else None
    )
    return _format_output(stdout, stderr, exit_code, note)


def _ps_quote(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def _run_persistent_windows(
    command: str, *, cwd: Path, mode: PermissionMode, session: _ShellSession
) -> str:
    state = session.state_dir
    cwd_file = state / "cwd"
    env_file = state / "env"
    out_file = state / "out"
    err_file = state / "err"
    for p in (out_file, err_file):
        with contextlib.suppress(FileNotFoundError):
            p.unlink()
    script = (
        f"$cwdFile={_ps_quote(cwd_file)}; $envFile={_ps_quote(env_file)}; "
        f"$outFile={_ps_quote(out_file)}; $errFile={_ps_quote(err_file)}; "
        f"if (Test-Path $cwdFile) {{ $saved=Get-Content $cwdFile -Raw; "
        f"if ($saved) {{ Set-Location $saved.Trim() }} }} "
        f"else {{ Set-Location {_ps_quote(cwd)} }}; "
        "if (Test-Path $envFile) { $savedEnv=Get-Content $envFile -Raw | ConvertFrom-Json; "
        '$savedEnv | ForEach-Object { Set-Item "Env:$($_.Name)" $_.Value } }; '
        f"& {{\n{command}\n}} 2> $errFile | Out-File -FilePath $outFile -Encoding utf8; "
        "$rc=if ($LASTEXITCODE -ne $null) { $LASTEXITCODE } else { 0 }; "
        "(Get-Location).Path | Set-Content $cwdFile; "
        "Get-ChildItem Env: | Select-Object Name,Value | ConvertTo-Json -Compress "
        "| Set-Content $envFile; "
        "exit $rc"
    )
    env = filtered_env(mode)
    kwargs: dict[str, Any] = {"cwd": str(cwd)}
    if env is not None:
        kwargs["env"] = env
    proc = subprocess.Popen(  # noqa: S603
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],  # noqa: S607
        **kwargs,
    )
    timed_out = False
    if session.timeout_secs <= 0:
        exit_code = proc.wait()
    else:
        deadline = time.monotonic() + session.timeout_secs
        while True:
            rc = proc.poll()
            if rc is not None:
                exit_code = rc
                break
            if time.monotonic() >= deadline:
                subprocess.run(  # noqa: S603
                    ["taskkill.exe", "/PID", str(proc.pid), "/T", "/F"],  # noqa: S607
                    capture_output=True,
                    check=False,
                )
                proc.kill()
                proc.wait()
                timed_out = True
                exit_code = -1
                break
            time.sleep(0.1)
    stdout = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else ""
    stderr = err_file.read_text(encoding="utf-8", errors="replace") if err_file.exists() else ""
    note = (
        f"[timed out after {session.timeout_secs}s — process killed; output is partial]"
        if timed_out
        else None
    )
    return _format_output(stdout, stderr, exit_code, note)
