"""`init`, the auth token, and the two servers' wiring (issue #18).

`init` writes `~/.chatgpt-use/auth.json` (`contract.json` → `paths.auth`) with
mode 0600 on unix. `mcp` loads that token when `--token` is omitted, and
`agent-mcp` stays on the ask lifecycle only.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from chatgpt_use.application import init
from chatgpt_use.domain.errors import RequestStatus


def test_a_token_is_generated_and_written(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    outcome = init.run(path, force=False, say=lambda _line: None)
    assert outcome.status is RequestStatus.completed
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["v"] == init.AUTH_VERSION
    assert body["token"].startswith("cgu-")
    assert len(body["token"]) == len("cgu-") + 32


def test_the_file_is_owner_only_on_unix(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    init.run(path, force=False, say=lambda _line: None)
    if os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600


def test_a_second_run_reports_the_existing_token(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    first = init.run(path, force=False, say=lambda _line: None)
    token = init.load_token(path)
    second = init.run(path, force=False, say=lambda _line: None)
    assert second.status is RequestStatus.completed
    assert "already exists" in (second.text or "")
    assert token is not None
    assert f"token: {token}" in (second.text or "")
    assert token in (first.text or "")


def test_force_regenerates_the_token(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    init.run(path, force=False, say=lambda _line: None)
    before = init.load_token(path)
    init.run(path, force=True, say=lambda _line: None)
    after = init.load_token(path)
    assert after != before


def test_load_token_tolerates_what_it_finds(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    assert init.load_token(path) is None, "missing file"
    path.write_text("not json", encoding="utf-8")
    assert init.load_token(path) is None, "not JSON"
    path.write_text('{"v": 1}', encoding="utf-8")
    assert init.load_token(path) is None, "no token"
    path.write_text('{"token": ""}', encoding="utf-8")
    assert init.load_token(path) is None, "empty token"
    path.write_text('{"token": "cgu-abc"}', encoding="utf-8")
    assert init.load_token(path) == "cgu-abc"


def test_the_next_steps_name_the_server_and_the_tunnel(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    outcome = init.run(path, force=False, say=lambda _line: None)
    text = outcome.text or ""
    assert "chatgpt-use mcp --port 8788" in text
    assert "cloudflared tunnel" in text
    assert "Settings → Apps" in text


def test_the_agent_mcp_server_exposes_only_the_ask_lifecycle() -> None:
    """The hard boundary: no local shell or file tool on stdio."""
    from chatgpt_use.adapters.mcp import server as stdio

    assert {tool["name"] for tool in stdio.TOOLS} == {"ask", "status", "resume", "cancel"}
