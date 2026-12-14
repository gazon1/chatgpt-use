"""The typed requests the CLI hands to the application layer.

One dataclass per command: the CLI parses, the application layer receives
already-typed values. This is the seam the later porting issues fill in.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import ClassVar

from ..domain.defaults import (
    CONNECTORS_SETTINGS_URL,
    DEFAULT_BUSY,
    DEFAULT_CONNECTOR,
    DEFAULT_HOST,
    DEFAULT_PROFILE,
    DEFAULT_PROJECT,
    DEFAULT_SESSION,
    DEFAULT_TIMEOUT,
    MCP_BASH_TIMEOUT,
    MCP_PORT,
    REVIEW_BASE,
    REVIEW_MAX_STEPS,
    RUN_MAX_STEPS,
    SERVE_PORT,
    WORK_MAX_TURNS,
    WORK_MODEL,
    WORK_TIMEOUT_FLOOR,
)
from ..domain.enums import (
    AuthMode,
    BusyPolicy,
    CleanupScope,
    DelegationMode,
    Executor,
    McpProfile,
    PermissionMode,
)

__all__ = [
    "AgentMcpRequest",
    "AskRequest",
    "CancelRequest",
    "ChannelOptions",
    "CommandRequest",
    "HandoffRequest",
    "InitRequest",
    "McpRequest",
    "RefreshRequest",
    "ResumeRequest",
    "ReviewRequest",
    "RunRequest",
    "ServeRequest",
    "SkillsDir",
    "StatusRequest",
    "UpgradeRequest",
    "WorkRequest",
    "validate_chat_title",
]


def validate_chat_title(title: str) -> None:
    """A title that is only whitespace is not a title.

    `--chat-title ""` would otherwise read as "no title was asked for", and
    the run would quietly do something else than what was asked for
    (review P2).
    """
    if not title.strip():
        raise ValueError(f"invalid chat title {title!r}: the title must not be empty")


@dataclass(frozen=True, slots=True)
class SkillsDir:
    """Where the MCP server looks for agent skills.

    Three states, and they must not collapse into each other: no value means
    the conventional root (`~/.claude/skills`), an empty string disables
    skill discovery, and a path is the root to expose.
    """

    path: Path | None = None
    disabled: bool = False


@dataclass(frozen=True, slots=True)
class ChannelOptions:
    """The options every command that drives the ChatGPT window accepts."""

    profile: str = DEFAULT_PROFILE
    session: str | None = None
    project: str = DEFAULT_PROJECT
    timeout: int = DEFAULT_TIMEOUT
    model: str | None = None
    busy: BusyPolicy = DEFAULT_BUSY
    #: A ChatGPT app to @-mention into every message, so its tools are offered
    #: to that turn. Only `work` sets it; empty mentions nothing.
    connector: str | None = None
    #: How patient the turn observation is (`work` waits minutes, not seconds).
    patient: bool = False
    #: When the tab this run opened may be closed (issue #99). `off` keeps
    #: every tab open, which is what a shared session always gets.
    cleanup: CleanupScope = CleanupScope.off
    #: Whether `--session` was given: a named session may be shared by
    #: another process, so it is never closed automatically.
    session_named: bool = False

    def __post_init__(self) -> None:
        # `--session` with no value is not "no session": every run reuses ONE
        # ChatGPT window (`contract.json` → `effective_default`).
        if self.session is None:
            object.__setattr__(self, "session", DEFAULT_SESSION)

    @property
    def close_tab(self) -> bool:
        """Whether this run may close the tab it opened."""
        return self.cleanup is not CleanupScope.off


@dataclass(frozen=True, slots=True)
class CommandRequest:
    """The base of every command request."""

    command: ClassVar[str]


@dataclass(frozen=True, slots=True)
class AskRequest(CommandRequest):
    command: ClassVar[str] = "ask"

    prompt: str
    files: tuple[str, ...] = ()
    images: tuple[str, ...] = ()
    mode: DelegationMode = DelegationMode.ask
    json_output: bool = False
    stdin: bool = False
    no_stdin: bool = False
    output_schema: Path | None = None
    request_id: str | None = None
    conversation: str | None = None
    channel: ChannelOptions = field(default_factory=ChannelOptions)


@dataclass(frozen=True, slots=True)
class RunRequest(CommandRequest):
    command: ClassVar[str] = "run"

    task: str
    cwd: Path | None = None
    approve: bool = False
    max_steps: int = RUN_MAX_STEPS
    permission_mode: PermissionMode = PermissionMode.trusted
    channel: ChannelOptions = field(default_factory=ChannelOptions)


@dataclass(frozen=True, slots=True)
class ReviewRequest(CommandRequest):
    command: ClassVar[str] = "review"

    base: str = REVIEW_BASE
    focus: str | None = None
    max_steps: int = REVIEW_MAX_STEPS
    keep: bool = False
    #: Print the exact first message the review would send, and send nothing
    #: (issue #72).
    dry_run: bool = False
    #: The local name of a persistent ChatGPT conversation (issue #71).
    conversation: str | None = None
    #: The visible title of that conversation, set through the page's own UI.
    chat_title: str | None = None
    channel: ChannelOptions = field(default_factory=ChannelOptions)


@dataclass(frozen=True, slots=True)
class ServeRequest(CommandRequest):
    command: ClassVar[str] = "serve"

    port: int = SERVE_PORT
    host: str = DEFAULT_HOST
    #: The shared secret a caller must present. Absent means no check, which is
    #: only acceptable on loopback — the use case refuses anything else. The
    #: CLI passes `""` when the flag is omitted, and the use case reads both
    #: the same way.
    token: str | None = None
    channel: ChannelOptions = field(default_factory=ChannelOptions)


@dataclass(frozen=True, slots=True)
class McpRequest(CommandRequest):
    command: ClassVar[str] = "mcp"

    port: int = MCP_PORT
    host: str = DEFAULT_HOST
    cwd: Path | None = None
    token: str | None = None
    profile: McpProfile = McpProfile.read_only
    permission_mode: PermissionMode = PermissionMode.safe
    auth_mode: AuthMode = AuthMode.token
    bash_timeout: int = MCP_BASH_TIMEOUT
    skills_dir: SkillsDir = SkillsDir()


@dataclass(frozen=True, slots=True)
class HandoffRequest(CommandRequest):
    command: ClassVar[str] = "handoff"

    packet: str
    to: Executor
    cwd: Path | None = None
    execute: bool = False


@dataclass(frozen=True, slots=True)
class InitRequest(CommandRequest):
    command: ClassVar[str] = "init"

    force: bool = False


@dataclass(frozen=True, slots=True)
class WorkRequest(CommandRequest):
    command: ClassVar[str] = "work"

    task: str
    loop: bool = False
    max_turns: int = WORK_MAX_TURNS
    connector: str = DEFAULT_CONNECTOR
    channel: ChannelOptions = field(default_factory=ChannelOptions)

    def __post_init__(self) -> None:
        # `work` needs minutes per turn and a non-Pro model
        # (`contract.json` → `effective_default`).
        #
        # The default applies when the flag was OMITTED, not when it was
        # given an empty value: Rust's `Option::or_else` keeps `Some("")`, so
        # `--model ""` stays `""` here too. The contract's `effective_default`
        # is what applies "when the flag is omitted"; an explicit value wins.
        model = self.channel.model
        object.__setattr__(
            self,
            "channel",
            replace(
                self.channel,
                timeout=max(self.channel.timeout, WORK_TIMEOUT_FLOOR),
                model=WORK_MODEL if model is None else model,
                # A custom app's tools are only offered to a message that
                # mentions it, and a working turn is quiet for minutes.
                connector=self.connector,
                patient=True,
            ),
        )


@dataclass(frozen=True, slots=True)
class RefreshRequest(CommandRequest):
    command: ClassVar[str] = "refresh"

    connector: str = DEFAULT_CONNECTOR
    url: str | None = None
    channel: ChannelOptions = field(default_factory=ChannelOptions)

    def __post_init__(self) -> None:
        # `refresh` opens the Connectors settings page unless it is told otherwise.
        if self.url is None:
            object.__setattr__(self, "url", CONNECTORS_SETTINGS_URL)


@dataclass(frozen=True, slots=True)
class AgentMcpRequest(CommandRequest):
    command: ClassVar[str] = "agent-mcp"

    channel: ChannelOptions = field(default_factory=ChannelOptions)


@dataclass(frozen=True, slots=True)
class StatusRequest(CommandRequest):
    command: ClassVar[str] = "status"

    request_id: str


@dataclass(frozen=True, slots=True)
class ResumeRequest(CommandRequest):
    command: ClassVar[str] = "resume"

    request_id: str
    output_schema: Path | None = None
    channel: ChannelOptions = field(default_factory=ChannelOptions)


@dataclass(frozen=True, slots=True)
class CancelRequest(CommandRequest):
    command: ClassVar[str] = "cancel"

    request_id: str
    channel: ChannelOptions = field(default_factory=ChannelOptions)


@dataclass(frozen=True, slots=True)
class UpgradeRequest(CommandRequest):
    command: ClassVar[str] = "upgrade"

    check: bool = False
    json_output: bool = False
