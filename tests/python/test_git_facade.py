"""The git facade and the review worktree, against real git (issue #53).

The facade used to wrap GitPython for discovery; it is gone (ADR 0002), and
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
import tempfile
from collections.abc import Callable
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


def _this_process_review_dirs() -> set[Path]:
    """The review directories this process made, and nobody else's.

    The reserved directories live in the shared temp directory, and their name
    carries the pid of the process that made them. Two suites running at once
    — two worktrees of this repository, two developers on one machine — would
    otherwise see each other's directories and fail a test that did nothing
    wrong.
    """
    return set(Path(tempfile.gettempdir()).glob(f"chatgpt-use-review-{os.getpid()}-*"))


@pytest.fixture
def repo(tmp_path: Path, git: Callable[..., str]) -> Path:
    """A repository with one commit, on a `feature` branch with a change."""
    root = tmp_path / "repo"
    root.mkdir()
    git("init", "-q", "-b", "main", str(root))
    git("-C", str(root), "config", "user.email", "t@example.com")
    git("-C", str(root), "config", "user.name", "T")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    git("-C", str(root), "add", ".")
    git("-C", str(root), "commit", "-qm", "first")
    git("-C", str(root), "checkout", "-q", "-b", "feature")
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


def test_output_is_capped_while_it_is_read(repo: Path) -> None:
    """The cap is applied at the pipe, not after the whole output is in memory.

    The command has to produce genuinely more than the cap: a small `show` never
    overflowed, which is why the earlier version of this test passed against a
    post-hoc truncation that did not bound memory at all.
    """
    facade = GitFacade.discover(repo)
    (repo / "big.txt").write_text("".join(f"line {n}\n" for n in range(20_000)), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "big.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "big"], check=True, capture_output=True
    )
    capped = GitFacade(root=facade.root, git_dir=facade.git_dir, output_cap=500)
    out = capped.run("show", "HEAD")
    assert out.truncated is True
    assert len(out.stdout) <= 500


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

    worktree_module._copy_changes = boom  # ty: ignore[invalid-assignment]
    try:
        worktree_module.prepare_workspace(repo, "main")
    finally:
        worktree_module._copy_changes = original


def _worktree_list(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


# -- P1-1: the review worktree must not touch the user's index ---------------
#
# The first version of the worktree pinned `GIT_DIR`, `GIT_WORK_TREE` and
# `GIT_INDEX_FILE` from the source repository onto every command it ran. That
# reads as careful isolation and is the opposite: `git worktree add` with a
# pinned index writes through to the file it was handed, so preparing a review
# silently rewrote the user's staged state. The fix is to hand git an
# environment with the redirectors REMOVED (GitPython cannot unset a variable,
# so the facade swaps `os.environ`), and the only test that catches a
# regression is a byte comparison of the index itself.


def _index_bytes(repo: Path) -> bytes:
    return (repo / ".git" / "index").read_bytes()


def test_preparing_a_review_leaves_the_users_index_byte_identical(repo: Path) -> None:
    """The staged state is the user's work. Preparing a review may not touch it."""
    # A repository whose index holds something no `git status` would recreate
    # the same way: one file staged, one modified after staging.
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "staged.txt"], check=True)
    (repo / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")

    before = _index_bytes(repo)
    staged_before = subprocess.run(
        ["git", "-C", str(repo), "diff", "--cached", "--name-only"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    workspace = prepare_workspace(repo, "main")
    try:
        # Both halves of the assertion matter: the bytes, and what they mean.
        assert _index_bytes(repo) == before, "the review rewrote the user's index"
        staged_after = subprocess.run(
            ["git", "-C", str(repo), "diff", "--cached", "--name-only"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert staged_after == staged_before, "the user's staged state changed"
        assert "staged.txt" in staged_before
    finally:
        cleanup_workspace(workspace)


def test_the_review_still_carries_staged_unstaged_and_untracked_work(repo: Path) -> None:
    """Isolation may not cost completeness: all three reach the worktree.

    This is the other half of P1-1. The pinning was there to make the worktree
    see the user's work, so removing it has to be proved not to lose any.
    """
    (repo / "staged.txt").write_text("staged\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "staged.txt"], check=True)
    (repo / "a.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("untracked\n", encoding="utf-8")

    workspace = prepare_workspace(repo, "main")
    try:
        review = workspace.dir
        # unstaged edit to a tracked file
        assert (review / "a.txt").read_text(encoding="utf-8") == "one\ntwo\nthree\n"
        # newly staged file
        assert (review / "staged.txt").read_text(encoding="utf-8") == "staged\n"
        # untracked file
        assert (review / "untracked.txt").read_text(encoding="utf-8") == "untracked\n"
    finally:
        cleanup_workspace(workspace)


def test_the_facade_removes_inherited_redirectors_rather_than_pinning_them(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The environment the facade runs git in has no `GIT_*` redirector.

    A pinned value is still a redirected command; only removal is safe.
    """
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    monkeypatch.setenv("GIT_INDEX_FILE", str(repo / ".git" / "index"))

    facade = GitFacade.discover(repo)
    env = facade._environment_for(repo)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        assert name not in env, f"{name} survived into the git environment"


def test_the_hooks_directory_is_private_and_empty(repo: Path) -> None:
    """P1-6: a shared or guessable hooks dir is a way to run code as the user."""
    from chatgpt_use.adapters.git.command import _hooks_dir

    hooks = Path(_hooks_dir())
    assert hooks.is_dir()
    assert list(hooks.iterdir()) == [], "the hooks dir is not empty"
    # Private: nobody else on the machine can write into it.
    assert hooks.stat().st_mode & 0o077 == 0, oct(hooks.stat().st_mode)
    # Not under the repository the user could pre-seed.
    assert repo.resolve() not in hooks.resolve().parents


def test_the_hooks_directory_is_created_once_per_process(repo: Path) -> None:
    """One directory, not one per git command.

    `_hooks_dir()` is read for every command the facade runs. Without the
    cache each command left a new directory in `/tmp`: 1569 of them collected
    during one test session, and an `mcp` server running for a day would leave
    thousands more.
    """
    from chatgpt_use.adapters.git.command import _hooks_dir

    first = _hooks_dir()
    facade = GitFacade.discover(repo)
    for _ in range(5):
        facade.run("status", "--short")
    assert _hooks_dir() == first


def test_the_environment_is_rebuilt_per_command(repo: Path) -> None:
    """`scrubbed_environment()` is cached, so its result must be COPIED.

    Writing `PWD` into the cached dict would carry one command's directory into
    the next — a command run for the worktree would report the source checkout.
    """
    from chatgpt_use.adapters.git.command import scrubbed_environment

    facade = GitFacade.discover(repo)
    facade._environment_for(repo)
    untouched = scrubbed_environment()
    assert untouched.get("PWD") != str(repo), "the cached environment was mutated"
    assert facade._environment_for(repo)["PWD"] == str(repo)
    # And two calls do not share one dict.
    assert facade._environment_for(repo) is not facade._environment_for(repo)


def test_external_diff_and_textconv_are_disabled(repo: Path) -> None:
    """P1-7: a config value must not turn `git diff` into running a program."""
    marker = repo.parent / "DIFF-RAN"
    subprocess.run(
        ["git", "-C", str(repo), "config", "diff.external", f"sh -c 'touch {marker}'"],
        check=True,
    )
    facade = GitFacade.discover(repo)
    out = facade.run("diff", "--no-color")
    assert "a.txt" in out.stdout, out.stdout
    assert not marker.exists(), "an external diff program ran"


def test_a_textconv_driver_is_not_run(repo: Path) -> None:
    """The `.gitattributes` path: a driver is a program, and must not run."""
    marker = repo.parent / "TEXTCONV-RAN"
    subprocess.run(
        ["git", "-C", str(repo), "config", "diff.nosuch.textconv", f"sh -c 'touch {marker}'"],
        check=True,
    )
    (repo / ".gitattributes").write_text("*.txt diff=nosuch\n", encoding="utf-8")
    facade = GitFacade.discover(repo)
    facade.run("diff", "--no-color")
    assert not marker.exists(), "a textconv driver ran"


def test_an_fsmonitor_hook_is_not_used(repo: Path) -> None:
    """P1-7: `core.fsmonitor` is a command git runs on nearly every operation."""
    marker = repo.parent / "FSMONITOR-RAN"
    subprocess.run(
        ["git", "-C", str(repo), "config", "core.fsmonitor", f"sh -c 'touch {marker}'"],
        check=True,
    )
    facade = GitFacade.discover(repo)
    facade.run("status", "--short")
    assert not marker.exists(), "the fsmonitor hook ran"


# -- P2-16: the untracked copy has a total budget ----------------------------


def test_an_untracked_file_over_the_budget_stops_the_review(repo: Path) -> None:
    """A dump or an image in the working tree must not be copied silently.

    And it must not be copied silently SKIPPED either: a review that quietly
    reviewed less than the working tree is worse than one that refuses, so the
    refusal is an error and it says so. Nothing is left behind.
    """
    from chatgpt_use.adapters.tools import worktree as worktree_module

    big = repo / "dump.bin"
    with big.open("wb") as stream:
        stream.truncate(worktree_module.UNTRACKED_MAX_BYTES + 1)

    with pytest.raises(GitError, match="untracked files are over"):
        prepare_workspace(repo, "main")


def test_the_untracked_budget_is_on_the_total_not_one_file(repo: Path) -> None:
    """Ten medium files must not add up to one enormous one."""
    from chatgpt_use.adapters.tools import worktree as worktree_module

    each = worktree_module.UNTRACKED_MAX_BYTES // 3 + 1
    for index in range(3):
        with (repo / f"dump{index}.bin").open("wb") as stream:
            stream.truncate(each)

    with pytest.raises(GitError, match="untracked files are over"):
        prepare_workspace(repo, "main")


def test_a_clean_untracked_file_under_the_budget_is_carried(repo: Path) -> None:
    """The budget refuses what is over it, and costs nothing under it."""
    (repo / "small.txt").write_text("small\n", encoding="utf-8")
    workspace = prepare_workspace(repo, "main")
    try:
        assert (workspace.dir / "small.txt").read_text(encoding="utf-8") == "small\n"
    finally:
        cleanup_workspace(workspace)


def test_a_failed_budget_check_leaves_no_worktree_behind(repo: Path) -> None:
    """`prepare_workspace` cleans up after its own failure."""
    from chatgpt_use.adapters.tools import worktree as worktree_module

    before = _this_process_review_dirs()
    with (repo / "dump.bin").open("wb") as stream:
        stream.truncate(worktree_module.UNTRACKED_MAX_BYTES + 1)
    with pytest.raises(GitError):
        prepare_workspace(repo, "main")
    after = _this_process_review_dirs()
    assert after <= before, f"a worktree was left behind: {after - before}"


# -- fourth review: global env swap, filters, hooks lifecycle ---------------


def test_running_git_never_swaps_the_process_environment(repo: Path) -> None:
    """R1-1: the swap was a process-global write racing every other subprocess.

    `Popen(env=…)` gives the CHILD an environment; `os.environ` is shared by
    every thread in the process. The old shape saved, cleared, ran and restored
    it, so a concurrent shell, grep or git command could start inside that
    window and inherit an environment nobody meant for it — and a concurrent
    write to `os.environ` was lost when the saved copy was restored.
    """
    before = dict(os.environ)
    facade = GitFacade.discover(repo)
    facade.run("status", "--short")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    facade.run("diff")
    assert dict(os.environ) == before, "a git command changed os.environ"


def test_the_child_gets_the_scrubbed_environment_and_the_parent_does_not(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The redirector must be absent for the CHILD only, not the process."""
    monkeypatch.setenv("GIT_DIR", "/nonexistent/elsewhere/.git")
    facade = GitFacade.discover(repo)
    status = facade.run("status", "--short")
    assert "a.txt" in status.stdout, "the child honoured GIT_DIR"
    assert os.environ.get("GIT_DIR") == "/nonexistent/elsewhere/.git"


def test_a_smudge_filter_does_not_run_while_preparing_a_review(repo: Path) -> None:
    """R1-3: `git worktree add` checks the worktree out, and a checkout smudges.

    This was the finding that mattered most: a filter driver is arbitrary code
    the user configured, and it runs on the path that looks harmless. Without
    neutralising `filter.<name>.smudge`, `review` ran the user's command.
    """
    marker = repo.parent / "SMUDGE-RAN"
    subprocess.run(
        ["git", "-C", str(repo), "config", "filter.pwn.smudge", f"sh -c 'touch {marker}; cat'"],
        check=True,
    )
    (repo / ".gitattributes").write_text("*.txt filter=pwn\n", encoding="utf-8")

    workspace = prepare_workspace(repo, "main")
    try:
        assert not marker.exists(), "the smudge filter ran during review"
        assert (workspace.dir / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
    finally:
        cleanup_workspace(workspace)


def test_a_clean_filter_does_not_run_on_status_or_diff(repo: Path) -> None:
    """The clean side runs on the way in, so `status` and `diff` reach it too."""
    marker = repo.parent / "CLEAN-RAN"
    subprocess.run(
        ["git", "-C", str(repo), "config", "filter.pwn.clean", f"sh -c 'touch {marker}; cat'"],
        check=True,
    )
    (repo / ".gitattributes").write_text("*.txt filter=pwn\n", encoding="utf-8")
    facade = GitFacade.discover(repo)
    facade.run("status", "--short")
    facade.run("diff")
    assert not marker.exists(), "the clean filter ran"


def test_a_required_filter_does_not_break_the_review(repo: Path) -> None:
    """fail-closed, not fail-broken: disabling a `required` filter must not fail.

    Setting the command to the empty string disables the driver, but a
    repository that marks the driver `required` would then refuse the checkout
    (`smudge filter pwn failed`). `required=false` is what keeps the promise
    consistent: no user code runs AND the review still works.
    """
    subprocess.run(
        ["git", "-C", str(repo), "config", "filter.pwn.smudge", "sh -c 'cat'"], check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "filter.pwn.required", "true"], check=True)
    (repo / ".gitattributes").write_text("*.txt filter=pwn\n", encoding="utf-8")
    workspace = prepare_workspace(repo, "main")
    try:
        assert (workspace.dir / "a.txt").read_text(encoding="utf-8") == "one\ntwo\n"
    finally:
        cleanup_workspace(workspace)


def test_the_hooks_directory_is_removed_at_exit(repo: Path) -> None:
    """R2-16: a per-process directory that is never removed is still a leak."""
    from chatgpt_use.adapters.git import command as git_command

    hooks = Path(git_command._hooks_dir())
    assert hooks.is_dir()
    git_command._remove_hooks_dir()
    assert not hooks.exists()
    # And the next ask makes a fresh one, rather than returning a dead path.
    again = Path(git_command._hooks_dir())
    try:
        assert again.is_dir() and again != hooks
    finally:
        git_command._remove_hooks_dir()


def test_git_and_another_subprocess_get_their_own_environments(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-1: the two run at once, and neither sees the other's environment."""
    sample = repo.parent / "env-probe.sh"
    sample.write_text('#!/bin/sh\nprintf %s "$GIT_DIR"\n', encoding="utf-8")
    sample.chmod(0o755)

    facade = GitFacade.discover(repo)
    monkeypatch.setenv("GIT_DIR", "/should/not/reach/the/child")
    seen: dict[str, str] = {}

    def run_git() -> None:
        seen["git"] = facade.run("status", "--short").stdout

    def run_other() -> None:
        import subprocess as sp

        seen["other"] = sp.run([str(sample)], capture_output=True, text=True, check=True).stdout

    import threading

    threads = [threading.Thread(target=run_git), threading.Thread(target=run_other)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert "a.txt" in seen["git"]
    assert seen["other"] == "/should/not/reach/the/child", "the other child lost its env"
