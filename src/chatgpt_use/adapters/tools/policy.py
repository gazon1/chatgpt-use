"""Tool permission and bash safety policy.

`docs/contract/contract.json` → `tools.bash_policy` and `tools.permission_modes`
are the arbiter. This module is pure: it classifies commands and filters env,
it never spawns a process.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

from ...domain.enums import PermissionMode

__all__ = [
    "DESTRUCTIVE_PATTERNS",
    "NETWORK_COMMANDS",
    "SECRET_ENV_MARKERS",
    "filtered_env",
    "gate_command",
    "is_secret_env",
]

DESTRUCTIVE_PATTERNS: tuple[str, ...] = (
    "rm -rf /",
    "rm -rf /*",
    "rm -rf ~",
    "rm -fr /",
    "rm -rf --no-preserve-root",
    "mkfs",
    "dd if=",
    ":(){",
    "> /dev/sd",
    "of=/dev/",
    "chmod -r 777 /",
    "chown -r",
    "format-volume",
    "clear-disk",
    "initialize-disk",
    "remove-partition",
    "format c:",
    "rd /s /q c:\\",
    "rmdir /s /q c:\\",
    "del /s /q c:\\",
)

NETWORK_COMMANDS: tuple[str, ...] = (
    "curl",
    "wget",
    "nc ",
    "ncat",
    "netcat",
    "ssh ",
    "scp ",
    "sftp",
    "telnet",
    "ftp ",
    "invoke-webrequest",
    "invoke-restmethod",
    "iwr",
    "irm",
    "start-bitstransfer",
    "test-netconnection",
    "bitsadmin",
    "certutil",
)

SECRET_ENV_MARKERS: tuple[str, ...] = (
    "SECRET",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "APIKEY",
    "API_KEY",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "ACCESS_KEY",
    "SESSION",
    "OPENAI",
    "ANTHROPIC",
    "AWS_",
)

_REMOVE_CMDS = ("remove-item", "rm ", "ri ", "del ", "rmdir ", "rd ", "erase ")
_REMOVE_ROOTS = (
    " c:\\",
    " c:/",
    " \\ ",
    " / ",
    " ~",
    " $home",
    " $env:userprofile",
    " $env:systemroot",
)


def _destructive_reason(command: str) -> str | None:
    lower = command.lower()
    for pattern in DESTRUCTIVE_PATTERNS:
        if pattern in lower:
            return f"destructive pattern {pattern!r}"
    if "-recurse" in lower and any(cmd in lower for cmd in _REMOVE_CMDS):
        padded = f"{lower} "
        if any(root in padded for root in _REMOVE_ROOTS):
            return "recursive Remove-Item on a root or home directory"
    return None


def _network_reason(command: str) -> str | None:
    lower = command.lower()
    if "net.webclient" in lower or "net.http.httpclient" in lower or "net.sockets." in lower:
        return 'network command "System.Net"'
    for segment in re.split(r"[|;&]", lower):
        head = segment.lstrip()
        for tool in NETWORK_COMMANDS:
            token = tool.strip()
            if head == token or head.startswith(token + " "):
                return f"network command {token!r}"
    return None


def gate_command(command: str, mode: PermissionMode) -> str | None:
    """Return a refusal reason when `command` is blocked by `mode`."""
    if mode is PermissionMode.dangerous:
        return None
    reason = _destructive_reason(command)
    if reason is not None:
        return reason
    if mode is PermissionMode.trusted:
        return None
    reason = _network_reason(command)
    if reason is not None:
        return reason
    if "$(" in command or "`" in command:
        return "command substitution ($(…) / backticks)"
    return None


def is_secret_env(name: str) -> bool:
    upper = name.upper()
    return any(marker in upper for marker in SECRET_ENV_MARKERS)


def filtered_env(
    mode: PermissionMode, base: Mapping[str, str] | None = None
) -> dict[str, str] | None:
    """The environment a bash child should see.

    `dangerous` inherits the process environment unchanged. Other modes get a
    rebuilt environment without secret-looking names.
    """
    if mode is PermissionMode.dangerous:
        return None
    source = dict(base) if base is not None else dict(os.environ)
    return {key: value for key, value in source.items() if not is_secret_env(key)}
