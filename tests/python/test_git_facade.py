"""The git facade and the review worktree, against real git (issue #53).

Issue #53 chose GitPython as the integration facade and named the conditions:
discovery through `Repo`, merge-base through commit objects, and the operations
with no faithful high-level equivalent through GitPython's own command wrapper.
It also named what must NOT happen: a `Repo` leaking past the adapter, hooks
running, and inherited `GIT_*` redirecting an operation.

These tests use real temporary repositories. Nothing is mocked: a mocked git
would pass while proving nothing about the semantics under test.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from chatgpt_use.adapters.git.command import (
    GIT_OUTPUT_CAP,
    GitError,
    GitFacade,
)
from chatgpt_use.adapters.tools.worktree import (
    cleanup_workspace,
    prepare_workspace,
)
from chatgpt_use.application.ports import ReviewWorkspace


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository with one commit, on a `feature` branch with a change."""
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
    git("checkout", "-q", "-b", "feature")
    (root / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    return root


# -- discovery and merge-base ------------------------------------------------


def test_discovery_finds_the_repository_from_a_subdirectory(repo: Path) -> None:
    sub = repo / "sub"
    sub.mkdir()
    facade = GitFacade.discover(sub)
    assert facade.root.resolve() == repo.resolve()


def test_a_path_outside_a_repository_is_refused(tmp_path: Path) -> None:
    outside = tmp_path / "nothing"
    outside.mkdir()
    with pytest.raises(GitError, match="must run inside a git repository"):
        GitFacade.discover(outside)


def test_a_bare_repository_is_refused(tmp_path: Path) -> None:
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    with pytest.raises(GitError, match="bare repository"):
        GitFacade.discover(bare)


def test_merge_base_is_the_commit_where_the_branch_left(repo: Path) -> None:
    facade = GitFacade.discover(repo)
    base = facade.merge_base("main")
    head_main = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert base == head_main


def test_an_unknown_base_names_the_problem(repo: Path) -> None:
    facade = GitFacade.discover(repo)
    with pytest.raises(GitError, match="no merge-base"):
        facade.merge_base("does-not-exist")


def test_no_repo_object_escapes_the_facade(repo: Path) -> None:
    """#53: application and the worktree get values, not GitPython objects."""
    facade = GitFacade.discover(repo)
    workspace = prepare_workspace(repo, "main")
    try:
        assert isinstance(workspace, ReviewWorkspace)
        assert isinstance(workspace.merge_base, str)
        assert isinstance(workspace.changed_files, int)
        assert not hasattr(workspace, "repo_object")
    finally:
        cleanup_workspace(workspace)
    assert facade.root.exists()


# -- isolation ---------------------------------------------------------------


def test_a_post_checkout_hook_does_not_run(repo: Path) -> None:
    """`git worktree add` fires `post-checkout`; a review must not run it."""
    marker = repo.parent / "HOOK-RAN"
    hooks = repo / ".git" / "hooks"
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
    hook.chmod(0o755)

    workspace = prepare_workspace(repo, "main")
    try:
        assert not marker.exists(), "the user's hook ran during prepare"
    finally:
        cleanup_workspace(workspace)


def test_inherited_git_redirectors_do_not_hijack_a_command(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`GIT_WORK_TREE`/`GIT_INDEX_FILE` survive into `Git.execute`; pin them."""
    other = repo.parent / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(other / ".git" / "objects"))

    facade = GitFacade.discover(repo)
    status = facade.run("status", "--short").stdout
    assert "a.txt" in status, f"the command looked at the wrong checkout: {status!r}"


def test_a_failing_command_is_a_git_error(repo: Path) -> None:
    facade = GitFacade.discover(repo)
    with pytest.raises(GitError, match="failed"):
        facade.run("rev-parse", "--verify", "no-such-ref")


def test_output_is_capped(repo: Path) -> None:
    facade = GitFacade.discover(repo)
    (repo / "big.txt").write_text("x\n" * 5000, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "big.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "big"], check=True, capture_output=True
    )
    capped = GitFacade(repo=facade.repo, root=facade.root, git_dir=facade.git_dir, output_cap=100)
    out = capped.run("show", "--stat", "HEAD")
    assert out.truncated is True
    assert len(out.stdout) <= 100


def test_the_default_cap_is_generous_but_finite() -> None:
    assert 100_000 < GIT_OUTPUT_CAP <= 10_000_000


# -- the worktree itself -----------------------------------------------------


def test_the_worktree_carries_tracked_and_untracked_work(repo: Path) -> None:
    (repo / "new.txt").write_text("untracked\n", encoding="utf-8")
    workspace = prepare_workspace(repo, "main")
    try:
        assert (workspace.dir / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
        assert (workspace.dir / "new.txt").read_text(encoding="utf-8") == "untracked\n"
        assert workspace.changed_files >= 1
    finally:
        cleanup_workspace(workspace)


def test_the_user_working_tree_is_untouched(repo: Path) -> None:
    workspace = prepare_workspace(repo, "main")
    try:
        (workspace.dir / "a.txt").write_text("changed in the review tree\n", encoding="utf-8")
        assert (repo / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
    finally:
        cleanup_workspace(workspace)


def test_a_filename_with_a_newline_is_counted(repo: Path) -> None:
    """`splitlines()` undercounts these; the count is NUL-delimited."""
    weird = repo / "line\nbreak.txt"
    weird.write_text("x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    (repo / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")

    workspace = prepare_workspace(repo, "main")
    try:
        assert workspace.changed_files >= 2
        assert (workspace.dir / "line\nbreak.txt").exists()
    finally:
        cleanup_workspace(workspace)


def test_a_binary_change_applies(repo: Path) -> None:
    blob = bytes(range(256)) * 4
    (repo / "bin.dat").write_bytes(blob)
    subprocess.run(["git", "-C", str(repo), "add", "bin.dat"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "bin"], check=True, capture_output=True
    )
    (repo / "bin.dat").write_bytes(blob + b"\x00\x01\x02")

    workspace = prepare_workspace(repo, "main")
    try:
        assert (workspace.dir / "bin.dat").read_bytes() == blob + b"\x00\x01\x02"
    finally:
        cleanup_workspace(workspace)


def test_a_tracked_symlink_stays_a_symlink(repo: Path) -> None:
    (repo / "target.txt").write_text("inner\n", encoding="utf-8")
    (repo / "link.txt").symlink_to(repo / "target.txt")
    subprocess.run(["git", "-C", str(repo), "add", "target.txt", "link.txt"], check=True)

    workspace = prepare_workspace(repo, "main")
    try:
        assert (workspace.dir / "link.txt").is_symlink()
    finally:
        cleanup_workspace(workspace)


def test_a_fifo_is_skipped_without_being_opened(repo: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("no FIFO support on this platform")
    os.mkfifo(repo / "pipe")
    workspace = prepare_workspace(repo, "main")
    try:
        assert not (workspace.dir / "pipe").exists()
    finally:
        cleanup_workspace(workspace)


def test_a_second_prepare_gets_its_own_directory(repo: Path) -> None:
    first = prepare_workspace(repo, "main")
    try:
        second = prepare_workspace(repo, "main")
        try:
            assert first.dir != second.dir
            assert first.dir.exists()
        finally:
            cleanup_workspace(second)
    finally:
        cleanup_workspace(first)


def test_cleanup_is_idempotent(repo: Path) -> None:
    workspace = prepare_workspace(repo, "main")
    cleanup_workspace(workspace)
    cleanup_workspace(workspace)  # must not raise
    assert not workspace.dir.exists()


def test_prepare_cleans_up_after_its_own_failure(repo: Path) -> None:
    """A failure mid-prepare still removes the worktree it registered."""
    before = _worktree_list(repo)
    with pytest.raises(GitError):
        # A base that exists but has no merge-base with HEAD fails after the
        # worktree has already been created by the real code path.
        _prepare_with_failing_copy(repo)
    assert _worktree_list(repo) == before


def _prepare_with_failing_copy(repo: Path) -> None:
    import chatgpt_use.adapters.tools.worktree as worktree_module

    original = worktree_module._copy_changes

    def boom(*_args: object, **_kwargs: object) -> None:
        raise GitError("simulated failure after worktree add")

    worktree_module._copy_changes = boom  # type: ignore[assignment]
    try:
        worktree_module.prepare_workspace(repo, "main")
    finally:
        worktree_module._copy_changes = original  # type: ignore[assignment]


def _worktree_list(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
