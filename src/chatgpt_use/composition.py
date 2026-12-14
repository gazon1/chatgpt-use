"""The composition root: the one place where the concrete parts are wired.

The CLI is handed a runtime; it never builds a browser, a filesystem or a
server itself. There is no container and no service locator — the wiring is
plain constructor arguments.

Only the dependencies a command actually reaches are wired here. The paths
and the other infrastructure services arrive with the port that uses them
(the receipts and the auth store), not before.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .adapters.auth.token_store import FileTokenStore
from .adapters.browser.chrome_use import find_binary
from .adapters.browser.session import BrowserOpener
from .adapters.http.app import create_app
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
from .application.use_cases import (
    AgentWorkflowPorts,
    HandoffPorts,
    LifecyclePorts,
    McpServerPort,
    PendingPortError,
    Ports,
    execute,
)
from .domain.enums import AuthMode, BusyPolicy, CleanupScope, McpProfile, PermissionMode
from .domain.errors import AppError, ErrorKind, RequestStatus
from .domain.models import CommandOutcome
from .domain.turn import SendOptions
from .infrastructure.conversations import ConversationStore
from .infrastructure.lifecycle import coordinator
from .infrastructure.paths import Paths
from .infrastructure.projects import ProjectState
from .infrastructure.receipts import ReceiptStore
from .infrastructure.surface_lock import SurfaceLock
from .infrastructure.throttle import Throttle
from .infrastructure.upgrade import SystemUpgrade

__all__ = [
    "EXECUTOR_TIMEOUT",
    "PRIVATE_SESSION_PREFIX",
    "Runtime",
    "build_channel",
    "build_runtime",
    "session_for",
    "session_is_exclusive",
]

#: The prefix of a session name this tool makes for a run of its own.
PRIVATE_SESSION_PREFIX = "chatgpt-use-"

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


def build_channel(
    options: ChannelOptions,
    *,
    conversation_id: str | None = None,
    on_latch: Callable[[str], None] | None = None,
) -> Channel:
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
        session=session_for(options),
        # A session of the run's own is the only one whose tabs may be
        # closed, and the only one in which a tab that appears is this
        # run's (issue #101).
        exclusive=session_is_exclusive(options),
        cleanup=options.cleanup,
        diagnostic=_diagnostic,
        profile=options.profile,
        project=options.project,
        timeout=float(options.timeout),
        options=SendOptions.work() if options.patient else None,
        connector=options.connector,
        conversation_id=conversation_id,
        on_latch=on_latch,
        # What the project flow remembers about a creation it could not
        # confirm. The note has to outlive the run that left it, or the
        # next run would create a second project with the same name.
        projects=ProjectState(paths),
    )
    return Channel(
        surface=lock,
        opener=opener,
        timeout=float(options.timeout),
        pacing=Throttle(paths.throttle_file, paths.ledger_file),
        cleanup=options.cleanup,
        say=_diagnostic,
    )


def session_for(options: ChannelOptions) -> str:
    """The chrome-use session this run drives.

    The shared `chatgpt-web` session is the default and stays shared: a
    session another process may be using is never closed behind its back.

    A run that may close its tab gets a session of its own instead. A name
    nobody else can be using is what makes the ownership provable, and a
    name the USER chose is not: it may be shared with another agent, so
    `--close-tab` and `--session` cannot be combined (issue #101).
    """
    if options.cleanup is CleanupScope.off:
        return options.session or ""
    if options.session_named:
        raise AppError(
            ErrorKind.error,
            "--close-tab cannot be combined with --session: a named session may be "
            "shared with another process, so its tab is never closed automatically",
        )
    return f"{PRIVATE_SESSION_PREFIX}{uuid4().hex}"


def session_is_exclusive(options: ChannelOptions) -> bool:
    """Is the session this run drives one that nobody else can be using?

    A session of the run's own is made for it — a name of this tool's own
    shape, with a uuid in it — and only when the run may close its tab. The
    shared `chatgpt-web` session and a name the user chose are both
    sessions another consumer may be using, and a session is not a run: the
    `created` mark the CLI puts on a tab speaks for the session, not for the
    run that closes it (issue #101).
    """
    return options.cleanup is not CleanupScope.off


class _ServePorts:
    """The `serve` command's ports: this root's channels, and the HTTP server."""

    def __init__(self) -> None:
        self._http = _HttpServer()

    def channel(self, options: ChannelOptions) -> Channel:
        """The channel every command uses, so `serve` shares the one lock."""
        return build_channel(options)

    async def run_server(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
        token: str = "",
    ) -> None:
        await self._http.serve(host=host, port=port, endpoint=endpoint, say=say, token=token)


#: How many HTTP requests may be in flight at once. The turn itself is
#: serialised by the channel's lock, so this is the queue in front of it: a few
#: callers waiting is ordinary, a hundred is a runaway client.
MAX_CONCURRENT_REQUESTS = 8


class _HttpServer:
    """The Litestar application, served by uvicorn until the process stops.

    Litestar owns the application and the routing; uvicorn is the ASGI server
    that gives it a socket. Both live here because this is the one layer that
    may know which framework is in use.
    """

    async def serve(
        self,
        *,
        host: str,
        port: int,
        endpoint: Callable[[str], Awaitable[str]],
        say: Callable[[str], None],
        token: str = "",
    ) -> None:
        import uvicorn

        say(f"anthropic-compatible endpoint ready on http://{host}:{port}")
        if token:
            say("bearer token required; send it as `Authorization: Bearer <token>`")
        # `log_level="warning"`: the endpoint's own stderr is the turn's
        # progress; uvicorn's per-request access log would drown it, and one
        # request per model call is a lot of lines.
        config = uvicorn.Config(
            create_app(endpoint, token=token),
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
            # One ChatGPT turn runs at a time, so a request beyond a small queue
            # can only wait for the ones ahead of it. Without a limit uvicorn
            # keeps accepting and buffering them; with one the excess is
            # refused instead of held in memory — which matters most when the
            # endpoint is bound beyond loopback.
            limit_concurrency=MAX_CONCURRENT_REQUESTS,
        )
        # `Server.serve` is awaited, not `uvicorn.run`: the CLI already owns
        # the event loop (it takes the lifecycle hold inside `asyncio.run`, so
        # a signal stops the child a turn started), and a server cannot start a
        # second one inside it. The server still handles its own SIGTERM.
        await uvicorn.Server(config).serve()


def build_runtime() -> Runtime:
    # The channel factory is handed in rather than imported: the application
    # layer never builds a browser itself, and the composition root is the
    # only place that knows how.
    paths = Paths.from_environment()
    ports = Ports(
        upgrade=SystemUpgrade(),
        serve=_ServePorts(),
        lifecycle=LifecyclePorts(
            receipts=ReceiptStore(paths),
            init=lambda request: init.run(
                FileTokenStore(paths.auth_file), force=request.force, say=_diagnostic
            ),
        ),
        agent=AgentWorkflowPorts(
            tool_specs=_specs_for_profile,
            tool_executor=_tool_executor,
            workspace=GitWorktree(),
        ),
        handoff=HandoffPorts(
            # Not `None`: a hung `codex exec` or `claude -p` must not hold
            # the command forever. Two hours is generous for a real coding run.
            runner=SubprocessRunner(default_timeout=EXECUTOR_TIMEOUT),
        ),
        mcp=McpServerPort(server=lambda request: _server(request, paths)),
        say=_diagnostic,
    )
    conversations = ConversationStore(paths)
    return Runtime(
        execute=lambda request: execute(
            request, channel=build_channel, ports=ports, conversations=conversations
        )
    )


class _LifecycleCalls:
    """What the remote MCP server tells the process lifecycle about.

    The protocol adapters may not import the infrastructure layer, so the
    composition root passes this port in: a SIGTERM has to reach the server
    and the calls it is serving, or the children they started stay behind.
    """

    def register(self, task: asyncio.Task[Any] | None) -> None:
        coordinator.register(task)

    def unregister(self, task: asyncio.Task[Any] | None) -> None:
        coordinator.unregister(task)


async def _server(request: CommandRequest, paths: Paths) -> CommandOutcome:
    """`mcp` (remote HTTP) and `agent-mcp` (stdio): the two servers.

    They are deliberately different surfaces: `agent-mcp` is called BY an agent
    and exposes only the ask lifecycle; `mcp` is called BY ChatGPT over a
    tunnel and exposes the local project tools. Neither is reachable from the
    other.
    """
    from .adapters.mcp import remote
    from .adapters.mcp import server as stdio
    from .adapters.mcp.oauth import OAuthServer, policy_from_env

    if isinstance(request, McpRequest):
        token = request.token or FileTokenStore(paths.auth_file).read()
        oauth = None
        if request.auth_mode is AuthMode.oauth:
            # OAuth mode: the shared secret is the authorization PASSWORD. With
            # no secret there is nothing to put in front of the form, and an
            # empty one would unlock it - so the server refuses to start
            # rather than serve an authorization that anyone can pass.
            if not token:
                raise PendingPortError(
                    "the oauth auth mode needs the shared secret: run "
                    "`chatgpt-use init` or pass --token"
                )
            # The issuer is the address the OPERATOR configures, not one the
            # request carries: a tunnel's host is the only thing a client
            # compares the discovery document with.
            oauth = OAuthServer(token, policy=policy_from_env(host=request.host, port=request.port))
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
        # The server runs IN this event loop, not in a worker thread: the
        # lifecycle that owns the process's SIGTERM has to reach the server
        # and the calls it is serving, and a thread cannot be cancelled into
        # doing that.
        await remote.run(
            catalog,
            host=request.host,
            port=request.port,
            cwd=cwd,
            profile=profile,
            permission_mode=request.permission_mode,
            token=token,
            oauth=oauth,
            skills_label=_skills_label(skills),
            bash_timeout=request.bash_timeout,
            lifecycle=_LifecycleCalls(),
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

    One cancel flag per executor: the workflow sets it when it is cancelled,
    and the shell polls it so a running command is killed rather than left
    behind.
    """
    del profile
    return ToolExecutor(
        cwd=cwd,
        permission_mode=permission_mode,
        auto_approve=auto_approve,
        cancelled=threading.Event(),
    )


def _diagnostic(line: str) -> None:
    """Everything the tool narrates goes to stderr: stdout is the envelope."""
    print(line, file=sys.stderr)
