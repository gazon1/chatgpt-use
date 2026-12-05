"""Findings of the sixth (10x-chat) review, and the guarantees they fixed."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    return tmp_path


def _executor(cwd: Path) -> ToolExecutor:
    return ToolExecutor(cwd=cwd, permission_mode=PermissionMode.safe, auto_approve=True)


# -- role A: read_file must refuse a special file, not block on it ----------


def test_a_special_file_is_refused_instead_of_blocking_the_read(tmp_path: Path) -> None:
    """read_file on a FIFO blocked for ever: open() waits for a writer.

    No error, no timeout: the turn simply never finished, and the model had
    nothing to act on. Reproduced before the fix: still blocked after 3s, and
    it stays blocked.
    """
    fifo = tmp_path / "pipe.txt"
    os.mkfifo(fifo)
    executor = _executor(tmp_path)
    done: list[tuple[bool, str]] = []

    def read() -> None:
        result = executor.execute("read_file", {"path": "pipe.txt"})
        done.append((result.ok, result.content))

    thread = threading.Thread(target=read, daemon=True)
    started = time.monotonic()
    thread.start()
    thread.join(timeout=10)

    assert not thread.is_alive(), "read_file still blocks on a named pipe"
    assert time.monotonic() - started < 5
    assert done, "the read never returned"
    ok, content = done[0]
    assert ok is False
    assert "not a regular file" in content
    assert "named pipe" in content


def test_a_directory_is_refused_as_a_read_target(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    result = _executor(tmp_path).execute("read_file", {"path": "sub"})
    assert result.ok is False
    assert "not a regular file" in result.content


def test_a_regular_file_still_reads(workspace: Path) -> None:
    result = _executor(workspace).execute("read_file", {"path": "a.txt"})
    assert result.ok is True
    assert "one" in result.content


# -- role A: a worktree smaller than the tree says so -----------------------


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one commit, on main."""
    import subprocess

    root = tmp_path / "repo"
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "first")
    return root


def test_an_excluded_untracked_entry_is_reported(repo: Path) -> None:
    """A review that skipped an entry must not look like it covered it."""
    from chatgpt_use.adapters.tools.worktree import cleanup_workspace, prepare_workspace

    secret = repo.parent / f"{repo.name}-secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    (repo / "outward.txt").symlink_to(secret)

    workspace = prepare_workspace(repo, "main")
    try:
        assert "outward.txt" in workspace.excluded
        assert (workspace.dir / "outward.txt").exists() is False
    finally:
        cleanup_workspace(workspace)


def test_a_complete_worktree_reports_no_exclusions(repo: Path) -> None:
    from chatgpt_use.adapters.tools.worktree import cleanup_workspace, prepare_workspace

    (repo / "plain.txt").write_text("x\n", encoding="utf-8")
    workspace = prepare_workspace(repo, "main")
    try:
        assert workspace.excluded == ()
    finally:
        cleanup_workspace(workspace)
