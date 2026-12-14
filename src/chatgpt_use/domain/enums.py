"""The vocabularies of the contract that the CLI accepts as values."""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    "AuthMode",
    "BusyPolicy",
    "CleanupScope",
    "DelegationMode",
    "Executor",
    "McpProfile",
    "PermissionMode",
]


class DelegationMode(StrEnum):
    """`contract.json` → `delegation.modes`."""

    ask = "ask"
    plan = "plan"
    review = "review"
    debug = "debug"
    research = "research"


class BusyPolicy(StrEnum):
    """`ask --busy`: wait for the window, or fail at once."""

    wait = "wait"
    fail = "fail"


class CleanupScope(StrEnum):
    """When a run may close the tab it opened (issue #99).

    Three answers, and the middle one is the point:

    - `off` — the tab stays open. The default, and what every shared
      session gets.
    - `request` — the tab is closed when the logical request is done.
    - `shutdown` — the tab is closed when the host stops, never
      before: a long-lived server keeps its tab while it serves.
    """

    off = "off"
    request = "request"
    shutdown = "shutdown"


class PermissionMode(StrEnum):
    """`contract.json` → `tools.permission_modes`."""

    safe = "safe"
    trusted = "trusted"
    dangerous = "dangerous"


class AuthMode(StrEnum):
    """`mcp --auth-mode`."""

    token = "token"
    oauth = "oauth"


class McpProfile(StrEnum):
    """`mcp --profile`: how much of the project the MCP server exposes."""

    read_only = "read-only"
    full = "full"


class Executor(StrEnum):
    """`handoff --to`: the local agent that runs the plan."""

    codex = "codex"
    claude_code = "claude-code"
