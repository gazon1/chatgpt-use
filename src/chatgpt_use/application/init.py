"""`chatgpt-use init`: the auth token the MCP server loads (issue #18).

`contract.json` → `paths.auth`: `~/.chatgpt-use/auth.json`, mode 0600 on unix,
holding `{"token": ..., "v": 1}`. `mcp` loads it when `--token` is omitted.

Transcribed from `src/cmd/init.rs`.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Callable
from pathlib import Path

from ..domain.errors import RequestStatus
from ..domain.models import CommandOutcome

__all__ = ["AUTH_VERSION", "load_token", "random_token", "run"]


#: The version marker the reference writes next to the token.
AUTH_VERSION = 1


def random_token() -> str:
    """`cgu-` plus 32 hex characters, from the OS random source."""
    return "cgu-" + secrets.token_hex(16)


def load_token(path: Path) -> str | None:
    """The saved token, or `None` when there is no readable one."""
    try:
        body = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        value = json.loads(body)
    except json.JSONDecodeError:
        return None
    token = value.get("token") if isinstance(value, dict) else None
    return token if isinstance(token, str) and token else None


def run(path: Path, *, force: bool, say: Callable[[str], None]) -> CommandOutcome:
    """Write the token, or report the one already there."""
    if path.exists() and not force:
        existing = load_token(path)
        if existing is not None:
            return CommandOutcome(
                status=RequestStatus.completed,
                text=(
                    f"auth token already exists at {path}\n"
                    f"token: {existing}\n"
                    "(re-run with --force to regenerate)"
                ),
            )

    token = random_token()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"token": token, "v": AUTH_VERSION}, indent=2), encoding="utf-8")
    if os.name != "nt":
        # Owner read/write only: the token is the gate on a tunneled server.
        path.chmod(0o600)
    say(f"wrote auth token to {path}")
    return CommandOutcome(
        status=RequestStatus.completed,
        text=(
            f"\u2713 wrote auth token to {path}\n"
            f"  token: {token}\n"
            "\n"
            "Next steps:\n"
            "  1. Start the MCP server (auto-loads the token):\n"
            "       chatgpt-use mcp --port 8788 --cwd <your project>\n"
            "  2. Expose it over a tunnel, e.g.:\n"
            "       cloudflared tunnel --url http://127.0.0.1:8788\n"
            "  3. In ChatGPT \u2192 Settings \u2192 Apps \u2192 Add custom connector, use the\n"
            f"     public URL with the token, e.g.  https://<host>/?token={token}\n"
            f"     (or header  Authorization: Bearer {token}), No-Auth mode.\n"
            "  Note: read-only profile by default; pass --profile full for write/bash "
            "(trusted only)."
        ),
    )
