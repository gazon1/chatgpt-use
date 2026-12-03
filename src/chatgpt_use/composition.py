"""The composition root: the one place where the concrete parts are wired.

The CLI is handed a runtime; it never builds a browser, a filesystem or a
server itself. There is no container and no service locator — the wiring is
plain constructor arguments.

Only the dependencies a command actually reaches are wired here. The paths
and the other infrastructure services arrive with the port that uses them
(the receipts and the auth store), not before.
"""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from .adapters.auth.token_store import FileTokenStore
from .adapters.browser.chrome_use import find_binary
from .adapters.browser.session import BrowserOpener
from .adapters.process.runner import SubprocessRunner
from .adapters.tools.catalog import catalog_for_profile
from .adapters.tools.executor import ToolExecutor
from .adapters.tools.skills import SkillRoots
from .adapters.tools.worktree import GitWorktree
from .application import init
from .application.channel import Channel
from .application.requests import (
    ChannelOptions,
    CommandRequest,
    McpRequest,
)
from .application.use_cases import Ports, execute
from .domain.enums import BusyPolicy, McpProfile, PermissionMode
from .domain.errors import AppError, ErrorKind, RequestStatus
from .domain.models import CommandOutcome
from .domain.turn import SendOptions
from .infrastructure.paths import Paths
from .infrastructure.receipts import ReceiptStore
from .infrastructure.surface_lock import SurfaceLock
from .infrastructure.throttle import Throttle
from .infrastructure.upgrade import SystemUpgrade

__all__ = ["EXECUTOR_TIMEOUT", "Runtime", "build_channel", "build_runtime"]

#: How long a `handoff --execute` run may take before it is killed.
EXECUTOR_TIMEOUT = 7200.0

#: What the user is told when there is no `chrome-use` to drive.
MISSING_BINARY = (
    "`chrome-use` is not installed — install it (no npm, no token):\n"
    "  curl -fsSL https://raw.githubusercontent.com/leeguooooo/chrome-use/main/install.sh | sh"
)


@dataclass(frozen=True, slots=True)
class Runtime:
    """Everything a command handler is allowed to reach."""

    execute: Callable[[CommandRequest], Awaitable[CommandOutcome]]


def build_channel(options: ChannelOptions) -> Channel:
    """The channel a command drives the ChatGPT window through.

    The lock is the Rust reference's: the same file, the same primitive, so
    the two implementations exclude each other during the transition. The wait
    limit is the command's own timeout — a run that waits longer than it
    would have taken to do the work is not worth queueing for.
    """
    binary = find_binary()
    if binary is None:
        raise AppError(ErrorKind.error, MISSING_BINARY)
    paths = Paths.from_environment()
    lock = SurfaceLock(
        paths.surface_lock,
        busy_fail=options.busy is BusyPolicy.fail,
        wait_limit=float(max(options.timeout, 1)),
    )
    opener = BrowserOpener(
        binary=binary,
        session=options.session or "",
        profile=options.profile,
        project=options.project,
        timeout=float(options.timeout),
        options=SendOptions.work() if options.patient else None,
        connector=options.connector,
    )
    return Channel(
        surface=lock,
        opener=opener,
        timeout=float(options.timeout),
        pacing=Throttle(paths.throttle_file, paths.ledger_file),
    )


def build_runtime() -> Runtime:
    # The channel factory is handed in rather than imported: the application
    # layer never builds a browser itself, and the composition root is the
    # only place that knows how.
    paths = Paths.from_environment()
    ports = Ports(
        upgrade=SystemUpgrade(),
        receipts=ReceiptStore(paths),
        say=_diagnostic,
        tool_specs=_specs_for_profile,
        tool_executor=_tool_executor,
        workspace=GitWorktree(),
        # Not `None`: a hung `codex exec` or `claude -p` must not hold the
        # command forever. Two hours is generous for a real coding run.
        runner=SubprocessRunner(default_timeout=EXECUTOR_TIMEOUT),
        init=lambda request: init.run(
            FileTokenStore(paths.auth_file), force=request.force, say=_diagnostic
        ),
        server=lambda request: _server(request, paths),
    )
    return Runtime(execute=lambda request: execute(request, channel=build_channel, ports=ports))


async def _server(request: CommandRequest, paths: Paths) -> CommandOutcome:
    """`mcp` (remote HTTP) and `agent-mcp` (stdio): the two servers.

    They are deliberately different surfaces: `agent-mcp` is called BY an agent
    and exposes only the ask lifecycle; `mcp` is called BY ChatGPT over a
    tunnel and exposes the local project tools. Neither is reachable from the
    other.
    """
    from .adapters.mcp import remote
    from .adapters.mcp import server as stdio

    if isinstance(request, McpRequest):
        token = request.token or FileTokenStore(paths.auth_file).read()
        cwd = Path(request.cwd) if request.cwd is not None else Path.cwd()
        skills = (
            SkillRoots(disabled=True)
            if request.skills_dir.disabled
            else SkillRoots(path=request.skills_dir.path)
        )
        profile = request.profile.value
        state_dir = paths.state_dir / "shell" if request.profile is McpProfile.full else None
        catalog = remote.ToolCatalog(
            specs=tuple(catalog_for_profile(profile)),
            executor=_mcp_executor(
                cwd=cwd,
                permission_mode=request.permission_mode,
                skills=skills,
                state_dir=state_dir,
                bash_timeout=request.bash_timeout,
            ),
            read_only=request.profile is McpProfile.read_only,
            all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
        )
        await anyio.to_thread.run_sync(
            lambda: remote.run(
                catalog,
                host=request.host,
                port=request.port,
                cwd=cwd,
                profile=profile,
                permission_mode=request.permission_mode,
                token=token,
                skills_label=_skills_label(skills),
                bash_timeout=request.bash_timeout,
            )
        )
        return CommandOutcome(status=RequestStatus.completed)
    await stdio.serve_stdio()
    return CommandOutcome(status=RequestStatus.completed)


def _specs_for_profile(profile: str) -> list[dict[str, Any]]:
    """The tool specs of one profile, as the text protocol and MCP consume them."""
    return [spec.model_dump(mode="json") for spec in catalog_for_profile(profile)]


def _mcp_executor(
    *,
    cwd: Path,
    permission_mode: PermissionMode,
    skills: SkillRoots,
    state_dir: Path | None,
    bash_timeout: int,
) -> ToolExecutor:
    """The remote server's executor: a persistent terminal under full profile.

    The shell's lifetime is the server's, so its state directory is chosen
    here rather than left as process global state (issue #17).
    """
    if state_dir is None:
        return ToolExecutor(
            cwd=cwd, permission_mode=permission_mode, auto_approve=True, skills=skills
        )
    return ToolExecutor.persistent(
        cwd=cwd,
        permission_mode=permission_mode,
        auto_approve=True,
        skills=skills,
        state_dir=state_dir,
        bash_timeout=bash_timeout,
    )


def _skills_label(skills: SkillRoots) -> str:
    if skills.disabled:
        return "discovery DISABLED"
    return f"list_skills/read_skill → {skills.path or '~/.claude/skills'}"


def _tool_executor(
    *, cwd: Path, permission_mode: PermissionMode, auto_approve: bool, profile: str
) -> ToolExecutor:
    """The local tools over one workspace.

    The profile is carried by the specs the caller offers: a call to a tool
    nobody offered is refused by the loop before it reaches the executor, so
    the executor itself does not filter.
    """
    del profile
    return ToolExecutor(cwd=cwd, permission_mode=permission_mode, auto_approve=auto_approve)


def _diagnostic(line: str) -> None:
    """Everything the tool narrates goes to stderr: stdout is the envelope."""
    print(line, file=sys.stderr)
