"""`init`, the auth token, and the two servers' wiring (issue #18).

`init` decides *what* to write; `adapters/auth/token_store.py` performs it.
`contract.json` → `paths.auth`: `~/.chatgpt-use/auth.json`, mode 0600 on unix,
written atomically and without following a link at the target.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from chatgpt_use.adapters.auth.token_store import AUTH_VERSION, FileTokenStore
from chatgpt_use.application import init
from chatgpt_use.domain.errors import RequestStatus


def _store(tmp_path: Path) -> FileTokenStore:
    return FileTokenStore(tmp_path / "auth.json")


def test_a_token_is_generated_and_written(tmp_path: Path) -> None:
    store = _store(tmp_path)
    outcome = init.run(store, force=False, say=lambda _line: None)
    assert outcome.status is RequestStatus.completed
    body = json.loads(store.path.read_text(encoding="utf-8"))
    assert body["v"] == AUTH_VERSION
    assert body["token"].startswith("cgu-")
    assert len(body["token"]) == len("cgu-") + 32


def test_the_file_is_owner_only_on_unix(tmp_path: Path) -> None:
    store = _store(tmp_path)
    init.run(store, force=False, say=lambda _line: None)
    if os.name != "nt":
        assert stat.S_IMODE(store.path.stat().st_mode) == 0o600


def test_the_directory_is_owner_only_on_unix(tmp_path: Path) -> None:
    """A 0600 file in a 0755 directory still lets someone replace it."""
    store = _store(tmp_path)
    init.run(store, force=False, say=lambda _line: None)
    if os.name != "nt":
        assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700


def test_a_second_run_reports_the_existing_token(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = init.run(store, force=False, say=lambda _line: None)
    token = store.read()
    second = init.run(store, force=False, say=lambda _line: None)
    assert second.status is RequestStatus.completed
    assert "already exists" in (second.text or "")
    assert token is not None
    assert f"token: {token}" in (second.text or "")
    assert token in (first.text or "")


def test_force_regenerates_the_token(tmp_path: Path) -> None:
    store = _store(tmp_path)
    init.run(store, force=False, say=lambda _line: None)
    before = store.read()
    init.run(store, force=True, say=lambda _line: None)
    assert store.read() != before


def test_the_write_does_not_follow_a_symlink_at_the_target(tmp_path: Path) -> None:
    """A link planted at the target must not be written through."""
    victim = tmp_path / "victim.txt"
    victim.write_text("untouched", encoding="utf-8")
    target = tmp_path / "auth.json"
    target.symlink_to(victim)

    FileTokenStore(target).write("cgu-test")

    # The rename replaced the LINK, so the victim is untouched.
    assert victim.read_text(encoding="utf-8") == "untouched"
    assert not target.is_symlink()
    assert json.loads(target.read_text(encoding="utf-8"))["token"] == "cgu-test"


def test_an_interrupted_write_leaves_the_old_file_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The temp file is renamed only after it is complete."""
    store = _store(tmp_path)
    store.write("cgu-first")
    before = store.path.read_text(encoding="utf-8")

    def _explode(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _explode)
    with pytest.raises(OSError, match="disk full"):
        store.write("cgu-second")
    monkeypatch.undo()

    assert store.path.read_text(encoding="utf-8") == before
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".auth-")]
    assert leftovers == [], "the temp file is removed on failure"


def test_read_tolerates_what_it_finds(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.read() is None, "missing file"
    store.path.write_text("not json", encoding="utf-8")
    assert store.read() is None, "not JSON"
    store.path.write_text('{"v": 1}', encoding="utf-8")
    assert store.read() is None, "no token"
    store.path.write_text('{"token": ""}', encoding="utf-8")
    assert store.read() is None, "empty token"
    store.path.write_text('{"token": "cgu-abc"}', encoding="utf-8")
    assert store.read() == "cgu-abc"


def test_the_next_steps_name_the_server_and_the_tunnel(tmp_path: Path) -> None:
    outcome = init.run(_store(tmp_path), force=False, say=lambda _line: None)
    text = outcome.text or ""
    assert "chatgpt-use mcp --port 8788" in text
    assert "cloudflared tunnel" in text
    assert "Settings → Apps" in text


def test_the_agent_mcp_server_exposes_only_the_ask_lifecycle() -> None:
    """The hard boundary: no local shell or file tool on stdio."""
    from chatgpt_use.adapters.mcp import server as stdio

    assert {tool["name"] for tool in stdio.TOOLS} == {"ask", "status", "resume", "cancel"}


# -- P2-14: the token read is bounded and refuses a non-regular file ---------


def test_a_token_file_over_the_cap_is_refused_rather_than_buffered(tmp_path: Path) -> None:
    """`stream.read()` used to take whatever was there.

    The file holds a short JSON object. Anything bigger is not a token file, and
    reading it would let a planted path cost the process its memory.
    """
    from chatgpt_use.adapters.auth.token_store import MAX_TOKEN_FILE_BYTES

    store = _store(tmp_path)
    store.path.write_text(
        '{"token": "' + "x" * (MAX_TOKEN_FILE_BYTES + 100) + '"}', encoding="utf-8"
    )
    assert store.read() is None


def test_a_token_file_at_the_cap_still_reads(tmp_path: Path) -> None:
    """The cap refuses what is over it, not what is exactly it."""
    from chatgpt_use.adapters.auth.token_store import MAX_TOKEN_FILE_BYTES

    store = _store(tmp_path)
    token = "t" * (MAX_TOKEN_FILE_BYTES - len('{"token": ""}'))
    store.path.write_text('{"token": "' + token + '"}', encoding="utf-8")
    assert store.path.stat().st_size == MAX_TOKEN_FILE_BYTES
    assert store.read() == token


def test_a_fifo_at_the_token_path_is_refused(tmp_path: Path) -> None:
    """The `fstat` type check, which is what covers Windows and closes the race.

    A FIFO is not a regular file and has no size to trust: opening it for a
    read would block until a writer arrives.
    """
    import os

    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(store.path)
    assert store.read() is None


def test_a_directory_at_the_token_path_is_refused(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.mkdir()
    assert store.read() is None
