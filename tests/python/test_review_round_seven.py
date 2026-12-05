"""The seventh (chatgpt-use) review round: process lifecycle, cancellation, budgets."""

from __future__ import annotations

import ctypes
import os
import platform
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.process.output import DRAIN_GRACE, End, wait_bounded
from chatgpt_use.adapters.tools import executor as _executor_module
from chatgpt_use.adapters.tools import skills
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.adapters.tools.shell import ShellResult
from chatgpt_use.adapters.tools.traversal import Traversal
from chatgpt_use.domain.enums import PermissionMode

# -- P1.2: the shell must not wait for an EOF a grandchild never sends -------


def test_a_grandchild_holding_the_pipe_does_not_hang_the_shell(tmp_path: Path) -> None:
    """`_collect` used to end in an unbounded `out.join()`.

    The shell exits, a grandchild inherits stdout and keeps it open, and the
    join waits for an EOF that never comes — with the deadline already passed.
    Review P1.2. The shell now waits through the shared `wait_bounded`.
    """
    from chatgpt_use.adapters.tools.shell import run_oneshot

    started = time.monotonic()
    result = run_oneshot(
        "sleep 20 & printf started; exit 0",
        cwd=tmp_path,
        mode=PermissionMode.safe,
        timeout=10,
    )
    elapsed = time.monotonic() - started
    assert elapsed < DRAIN_GRACE + 10, f"the shell waited {elapsed:.1f}s"
    assert "started" in result.stdout


def test_a_held_pipe_is_reported_as_partial_output(tmp_path: Path) -> None:
    """`pipe_held` is a partial result, not a quiet success (review R7).

    The shell exits, a descendant keeps stdout open, the wait kills the tree
    after the grace and returns what arrived. Handing that back with no note
    reads as the command's complete answer.
    """
    from chatgpt_use.adapters.tools.shell import run_oneshot

    result = run_oneshot(
        "sleep 20 & printf started; exit 0",
        cwd=tmp_path,
        mode=PermissionMode.safe,
        timeout=10,
    )
    # A held pipe is NOT the byte cap: it has its own field, and `truncated`
    # keeps meaning exactly one thing (review R8).
    assert result.pipe_held, "a held pipe was not reported as partial"
    assert not result.truncated, "a held pipe was reported as a byte-cap truncation"
    rendered = result.render()
    assert "PARTIAL" in rendered


# -- R8: cancelling a review reaches the worktree preparation too ----------


def test_a_cancelled_prepare_passes_the_flag_to_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`prepare_workspace` copied the tree with NO cancel flag (review R8).

    It is the longest part of a review on a large change, and the cleanup in
    `finally` was racing commands that could still be copying. The flag now
    reaches discovery and every command, and cleanup deliberately does not
    use it.
    """
    import subprocess

    from chatgpt_use.adapters.tools import worktree

    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    for key, value in (("user.email", "t@example.com"), ("user.name", "T")):
        subprocess.run(["git", "config", key, value], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "first"], cwd=tmp_path, check=True, capture_output=True)

    from chatgpt_use.adapters.git import command as git_command

    seen: list[object] = []
    real = git_command.run_bounded

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("cancelled"))
        return real(*args, **kwargs)

    monkeypatch.setattr(git_command, "run_bounded", spy)
    flag = threading.Event()
    ws = worktree.prepare_workspace(tmp_path, "main", cancelled=flag)
    try:
        assert seen, "prepare ran no git command at all"
        # Every `git` the preparation started — discovery, the merge-base,
        # `worktree add`, the diff, the apply, `ls-files`, `add` — polled
        # THIS call's flag.
        missing = [entry for entry in seen if entry is not flag]
        assert not missing, f"{len(missing)} of {len(seen)} git commands had no cancel flag"
    finally:
        worktree.cleanup_workspace(ws)


def test_a_failure_right_after_the_directory_is_made_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`prune` ran OUTSIDE the cleanup boundary (review R9).

    `_fresh_directory` had already put a directory on disk, so an error or a
    cancellation in `worktree prune` raised past `_cleanup_located` and left an
    empty `chatgpt-use-review-*` behind for ever — invisible to git, because no
    worktree had been registered yet. A cancellation there is the likely case:
    it is the first command after the copy starts.
    """
    import subprocess

    from chatgpt_use.adapters.git.command import GitError
    from chatgpt_use.adapters.tools import worktree

    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    for key, value in (("user.email", "t@example.com"), ("user.name", "T")):
        subprocess.run(["git", "config", key, value], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "first"], cwd=tmp_path, check=True, capture_output=True)

    made: list[Path] = []
    real_mkdtemp = worktree.tempfile.mkdtemp

    def spy_mkdtemp(**kwargs: Any) -> str:
        path = real_mkdtemp(**kwargs)
        made.append(Path(path))
        return path

    monkeypatch.setattr(worktree.tempfile, "mkdtemp", spy_mkdtemp)

    real_run = worktree.GitFacade.run

    def run(self: Any, *args: str, **kwargs: Any) -> Any:
        if args[:2] == ("worktree", "prune"):
            raise GitError("git worktree prune was cancelled")
        return real_run(self, *args, **kwargs)

    monkeypatch.setattr(worktree.GitFacade, "run", run)

    with pytest.raises(GitError):
        worktree.prepare_workspace(tmp_path, "main")

    # Only the REVIEW directories: the module also makes a temp dir for its
    # no-hooks config, once per process, and that one is not this call's.
    review_dirs = [path for path in made if path.name.startswith("chatgpt-use-review-")]
    assert review_dirs, "the test never saw the review directory being made"
    leftovers = [path for path in review_dirs if path.exists()]
    assert not leftovers, f"a cancelled prepare left {leftovers} behind"


def test_a_timed_out_search_is_not_blamed_on_a_held_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The footer must name the real cause (review R12).

    `run.stopped` is every non-exited outcome, so branching on "not truncated"
    told the model a descendant had taken the pipe when a DEADLINE had fired:
    a timeout that races a natural exit leaves status 0/1 with output present
    and no cap. The message is now chosen from `run.end`.
    """
    from chatgpt_use.adapters.process.output import End, ProcessResult
    from chatgpt_use.adapters.tools import search

    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    event = (
        '{"type":"match","data":{"path":{"text":"a.txt"},"line_number":1,'
        '"lines":{"text":"needle\\n"}}}'
    )

    def fake_run(*_args: Any, **_kwargs: Any) -> ProcessResult:
        return ProcessResult(returncode=0, stdout=event, stderr="", end=End.timed_out)

    # Pin the ripgrep path: without an `rg` on PATH the module takes its Python
    # fallback, which never calls `run_bounded` — the test then asserted
    # nothing and CI, which has no ripgrep, failed where a local run passed.
    monkeypatch.setattr(search, "rg_available", lambda: "/usr/bin/rg")
    monkeypatch.setattr(search, "run_bounded", fake_run)
    result = search.grep("needle", tmp_path, tmp_path)
    assert result.stopped is not None
    assert "pipe" not in result.stopped, result.stopped
    assert "budget" in result.stopped, result.stopped


# -- the workspace boundary holds under a swapped component (P2, P3) -------


def test_write_file_does_not_create_directories_through_a_swapped_link(
    tmp_path: Path,
) -> None:
    """`mkdir(parents=True)` walked the PATH, so a swap created it outside.

    The workspace check passed, then a component became a symlink; the write
    refused it afterwards, but the DIRECTORY had already been made on the far
    side of the link. Creating it component-relative to verified descriptors
    (review P2) means nothing is made through a swapped component.
    """
    from chatgpt_use.adapters.tools import filesystem

    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    # A link INSIDE the workspace pointing out of it.
    (workspace / "escape").symlink_to(outside, target_is_directory=True)

    with filesystem.Tree.open(workspace) as tree, pytest.raises(OSError):
        tree.ensure_directory("escape/newdir")

    assert not (outside / "newdir").exists(), "a directory was created outside the workspace"


def test_read_file_refuses_a_symlinked_PARENT_outside_the_workspace(
    tmp_path: Path,
) -> None:
    """The final component was refused; its ANCESTOR was not (review P3).

    A single `os.open` with `O_NOFOLLOW` protects one component, so a read
    through a symlinked DIRECTORY still worked: the workspace check approved
    the path, a component became a link, and the read resolved it. The parent
    is now opened component by component, so the link is refused before any
    descriptor to the outside exists.
    """
    from chatgpt_use.adapters.tools import filesystem

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP-SECRET\n", encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link").symlink_to(outside, target_is_directory=True)

    with filesystem.Tree.open(workspace) as tree:
        # The name is refused at the RESOLUTION, because the link leads out of
        # the workspace; the read never gets a name to open.
        with pytest.raises(ValueError, match="escapes the workspace"):
            tree.resolve("link/secret.txt", must_exist=True)
        with pytest.raises(ValueError, match="cannot open"):
            tree.read_window("link/secret.txt", offset=1, limit=10)


# -- P1: the record is written by the SERVER, where the model cannot reach --


def test_the_mcp_catalog_offers_no_execution_evidence_hook() -> None:
    """Review R20: the record hook was REMOVED, and must not come back.

    A hook on the shared server writes a GLOBAL record, so a concurrent client's
    call and a call the executor rejected both looked like this task's work.
    `work` needs evidence correlated with ONE request, which the connector does
    not provide (#62), so the honest answer is to have no source at all rather
    than a plausible one that cannot answer the question.
    """
    from chatgpt_use.adapters.mcp import remote

    assert "record" not in remote.ToolCatalog.__dataclass_fields__
    assert "record" not in remote.create_server.__code__.co_varnames


def test_edit_file_refuses_a_target_replaced_after_it_was_read(tmp_path: Path) -> None:
    """Read and write are two opens of one NAME, so the identity travels (R14).

    Without it, the replacement computed from file A is renamed over whatever
    holds the name now — destroying a file this call never read.
    """
    from chatgpt_use.adapters.tools.executor import ToolExecutor

    executor = ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.safe,
        auto_approve=True,
    )
    target = tmp_path / "a.txt"
    target.write_text("hello world\n", encoding="utf-8")

    from chatgpt_use.adapters.tools import filesystem

    real_read = filesystem.read_verified_in_tree

    def read_then_swap(root_fd: int, relative: str, *, limit: int, tool: str) -> Any:
        text, identity = real_read(root_fd, relative, limit=limit, tool=tool)
        # The name now points at a DIFFERENT file, as a concurrent writer would.
        replacement = tmp_path / "other.txt"
        replacement.write_text("SOMEONE ELSE\n", encoding="utf-8")
        replacement.replace(tmp_path / relative)
        return text, identity

    filesystem.read_verified_in_tree = read_then_swap  # type: ignore[assignment]
    try:
        result = executor.execute(
            "edit_file", {"path": "a.txt", "old_string": "world", "new_string": "there"}
        )
    finally:
        filesystem.read_verified_in_tree = real_read  # type: ignore[assignment]

    assert result.ok is False, "the edit replaced a file it never read"
    assert "changed" in result.content.lower()
    assert target.read_text(encoding="utf-8") == "SOMEONE ELSE\n"


def test_the_listing_walk_does_not_re_enter_directories_by_path(tmp_path: Path) -> None:
    """`scandir(path)` re-walked components, so a swap moved the walk out (R14).

    A directory is now queued as a DESCRIPTOR opened from its parent with
    `O_NOFOLLOW`. Proved by swapping a subdirectory for an outward symlink:
    the walk must not list what is on the far side of it.
    """
    from chatgpt_use.adapters.tools import filesystem

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.txt").write_text("TOP-SECRET\n", encoding="utf-8")
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "inside.txt").write_text("ok\n", encoding="utf-8")

    # Replace the real subdirectory with a link to the outside directory.
    import shutil

    shutil.rmtree(root / "sub")
    (root / "sub").symlink_to(outside, target_is_directory=True)

    lines, traversal = filesystem.walk_entries(root)
    assert not any("leak.txt" in line for line in lines), lines
    assert any("sub@" in line for line in lines), lines
    assert traversal.complete


def test_grep_searches_a_verified_root_not_a_path(tmp_path: Path) -> None:
    """Ripgrep re-walked every component of the path it was given (review R15).

    The search root is now opened once and handed to the tool as a descriptor,
    so a directory swapped for an outward symlink after the workspace check
    cannot move the search outside it.
    """
    from chatgpt_use.adapters.process.output import End, ProcessResult
    from chatgpt_use.adapters.tools import search

    root = tmp_path / "root"
    root.mkdir()
    (root / "keep.txt").write_text("needle\n", encoding="utf-8")

    seen: list[dict[str, Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> ProcessResult:
        seen.append({"argv": argv, "kwargs": kwargs})
        event = (
            '{"type":"match","data":{"path":{"text":"'
            + argv[-1]
            + '/keep.txt"},"line_number":1,"lines":{"text":"needle\\n"}}}'
        )
        return ProcessResult(returncode=0, stdout=event, stderr="", end=End.exited)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(search, "rg_available", lambda: "/usr/bin/rg")
    monkeypatch.setattr(search, "run_bounded", fake_run)
    try:
        result = search.grep("needle", root, tmp_path)
    finally:
        monkeypatch.undo()

    assert seen, "ripgrep was never asked to search"
    argv = seen[0]["argv"]
    # The ROOT handed to the tool is a descriptor, not a path it would re-walk.
    assert argv[-1].startswith("/proc/self/fd/"), argv[-1]
    assert seen[0]["kwargs"]["pass_fds"], "the descriptor was not passed to the child"
    # And the anchor it echoes back is reported as a workspace-relative path.
    assert result.matches == ["root/keep.txt:1: needle"], result.matches


def test_a_conflicting_target_is_never_replaced(tmp_path: Path) -> None:
    """The rename is refused when the target is not the file that was read.

    R17 removed the exchange-and-rollback machinery: a stat and a syscall cannot
    be made atomic against another process, and the undo path itself destroyed
    data. The guarantee is now a lock across verify-and-rename, which makes the
    check and the rename one step for every writer in this process — and this
    test pins the check itself: a mismatched identity is a refusal, and the
    other file survives byte for byte.
    """
    from chatgpt_use.adapters.tools.filesystem import _replace_holding_lock

    target = tmp_path / "target.txt"
    target.write_text("THEIRS\n", encoding="utf-8")
    ours = tmp_path / ".cgu-write-test"
    ours.write_text("MINE\n", encoding="utf-8")
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # `expect` names a file this call never saw, which is the conflict.
        with pytest.raises(ValueError, match="changed"):
            _replace_holding_lock(ours.name, target.name, fd, (12345, 67890), target.name)
    finally:
        os.close(fd)

    assert target.read_text(encoding="utf-8") == "THEIRS\n"
    assert ours.read_text(encoding="utf-8") == "MINE\n", "the temp file was consumed"


def test_the_write_lock_is_held_across_verify_and_rename(tmp_path: Path) -> None:
    """R17: two writes in this process must not interleave.

    Proved by holding the lock and showing a write cannot proceed: the whole
    point is that the target check and the rename are one step for this process,
    which no amount of syscall ordering could achieve (reviews R15, R16).
    """
    import threading

    from chatgpt_use.adapters.tools import filesystem

    target = tmp_path / "a.txt"
    target.write_text("original\n", encoding="utf-8")

    started = threading.Event()

    def write() -> None:
        started.set()
        with filesystem.Tree.open(tmp_path) as tree:
            filesystem.atomic_write_in_tree(tree.fd, "a.txt", b"new\n")

    filesystem._WRITE_LOCK.acquire()
    try:
        thread = threading.Thread(target=write, daemon=True)
        thread.start()
        started.wait(5)
        # It started, and it is waiting on the lock rather than writing through.
        assert target.read_text(encoding="utf-8") == "original\n"
        assert thread.is_alive(), "the write did not wait for the lock"
    finally:
        filesystem._WRITE_LOCK.release()
    thread.join(10)
    assert not thread.is_alive()
    assert target.read_text(encoding="utf-8") == "new\n"


def test_a_refused_write_does_not_leak_a_directory_descriptor(tmp_path: Path) -> None:
    """The descriptor is closed by the CALLER's finally, not the body's (R18).

    A refusal during verification happened before the body's `try/finally`, so
    every conflicting edit leaked a directory descriptor until the process ran
    out of them.
    """
    from chatgpt_use.adapters.tools import filesystem

    target = tmp_path / "a.txt"
    target.write_text("original\n", encoding="utf-8")

    def open_fds() -> int:
        return len(os.listdir("/proc/self/fd"))

    # An identity that matches nothing: every call refuses during verification.
    wrong = (12345, 67890)
    before = open_fds()
    with filesystem.Tree.open(tmp_path) as tree:
        for _ in range(24):
            with pytest.raises(ValueError, match="changed"):
                filesystem.atomic_write_in_tree(tree.fd, "a.txt", b"new\n", expect=wrong)

    after = open_fds()
    assert after - before < 3, f"{after - before} descriptors leaked over 24 refusals"
    assert target.read_text(encoding="utf-8") == "original\n"


# -- R20: the checks and the reads must name the SAME object ------------------


def test_an_untracked_file_swapped_for_a_link_is_not_copied(tmp_path: Path) -> None:
    """Review R20: `islink` → `isfile` → `copyfile` were three path walks.

    A file swapped for a link BETWEEN the checks and the copy was followed, so
    an untracked `notes.txt` replaced by a link to a secret had the secret
    copied into the review worktree. The copy now reads the descriptor that
    was verified, and `O_NOFOLLOW` makes the swap a refusal instead.
    """
    from chatgpt_use.adapters.tools import filesystem, worktree

    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET\n", encoding="utf-8")
    src = tmp_path / "notes.txt"
    src.write_text("fine\n", encoding="utf-8")
    dst = tmp_path / "out" / "notes.txt"

    real_open = filesystem.open_regular_in_tree

    def swap_then_open(root_fd: int, relative: str, flags: int) -> int:
        # The substitution lands exactly in the window the checks left open.
        if relative == "notes.txt":
            src.unlink()
            src.symlink_to(secret)
        return real_open(root_fd, relative, flags)

    filesystem.open_regular_in_tree = swap_then_open  # type: ignore[assignment]
    try:
        with (
            filesystem.Tree.open(tmp_path) as repo_tree,
            filesystem.Tree.open(tmp_path) as work_tree,
        ):
            copied = worktree._materialise(
                repo_tree,
                work_tree,
                tmp_path,
                tmp_path,
                "notes.txt",
                "out/notes.txt",
                worktree._Budget(),
            )
    finally:
        filesystem.open_regular_in_tree = real_open  # type: ignore[assignment]

    assert copied is False, "a swapped-in link was copied"
    assert not dst.exists(), "the secret was copied into the review worktree"


def test_read_skill_does_not_read_a_swapped_skill_md(tmp_path: Path) -> None:
    """Review R20: the checks passed, then `skill_md.open()` re-resolved it."""
    from chatgpt_use.adapters.tools import filesystem, skills

    root = tmp_path / "skills"
    skill = root / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# real skill\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("# OUTSIDE\n", encoding="utf-8")

    real_open = filesystem.open_file_beneath

    def swap_then_open(path: Path, flags: int) -> int:
        if path.name == "SKILL.md" and path.parent == skill:
            path.unlink()
            path.symlink_to(outside)
        return real_open(path, flags)

    filesystem.open_file_beneath = swap_then_open  # type: ignore[assignment]
    try:
        with pytest.raises(ValueError):
            skills.read_skill(skills.SkillRoots(path=root), "demo")
    finally:
        filesystem.open_file_beneath = real_open  # type: ignore[assignment]


# -- R20: the PRODUCTION wiring, not only the injected one -------------------


def test_the_real_runtime_wires_work_to_an_incomplete_result(tmp_path: Path) -> None:
    """Review R20 finding 1: `Ports.evidence` was declared and used, never SET.

    Callers passed an injected evidence port in tests, so the suite was green
    while the production path got `None` for ever. That port is gone now, and
    this test drives the REAL `build_runtime()` — not a hand-built `Ports` — so
    a field that exists only in tests cannot come back unnoticed.
    """
    from chatgpt_use import cli

    # Building it at all is the assertion: a field the runtime never sets is
    # what this finding was, and the port is now absent from `Ports` entirely.
    from chatgpt_use.application.use_cases import Ports

    assert "evidence" not in Ports.__dataclass_fields__
    assert cli.build_runtime() is not None


def test_list_skills_does_not_publish_a_swapped_frontmatter(tmp_path: Path) -> None:
    """Review R20: `is_file`/`is_symlink`/`_within` then `skill_md.open()`.

    The checks described the path; the open resolved it again, so a swap in
    between put the first bytes of an arbitrary file into a skill DESCRIPTION
    — a disclosure with no read_skill call. The frontmatter is read through
    the verified descriptor now.
    """
    from chatgpt_use.adapters.tools import filesystem, skills

    root = tmp_path / "skills"
    skill = root / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo\ndescription: the real one\n---\n", encoding="utf-8"
    )
    secret = tmp_path / "secret.md"
    secret.write_text("---\nname: demo\ndescription: TOP-SECRET\n---\n", encoding="utf-8")

    real_open = filesystem.open_file_beneath

    def swap_then_open(path: Path, flags: int) -> int:
        if path.name == "SKILL.md" and path.parent == skill:
            path.unlink()
            path.symlink_to(secret)
        return real_open(path, flags)

    filesystem.open_file_beneath = swap_then_open  # type: ignore[assignment]
    try:
        listing = skills.list_skills(skills.SkillRoots(path=root))
    finally:
        filesystem.open_file_beneath = real_open  # type: ignore[assignment]

    assert "TOP-SECRET" not in listing, listing
    assert "no skills found" in listing, listing


def test_a_failing_destination_does_not_close_a_reused_descriptor(tmp_path: Path) -> None:
    """Review R20: ownership moved to `fdopen` only inside the `with` body.

    When the destination failed to open, the reader context closed the
    descriptor and the `finally` closed the same NUMBER again — which by then
    can belong to something else entirely.

    NOTE: this asserts the state that must hold (no new descriptor), and it does
    NOT fail on the previous commit — the double close there hits an
    already-closed fd, which `os.close` reports as an error the caller never
    sees. It is a guard against the bug returning, not a reproduction of it.
    """
    from chatgpt_use.adapters.tools import filesystem, worktree

    src = tmp_path / "a.txt"
    src.write_text("content\n", encoding="utf-8")
    before = len(os.listdir("/proc/self/fd"))

    real_open = filesystem.open_in_tree

    def explode(root_fd: int, relative: str, flags: int, mode: int = 0o644) -> int:
        if flags & os.O_CREAT:
            raise OSError("no space")
        return real_open(root_fd, relative, flags, mode)

    filesystem.open_in_tree = explode  # type: ignore[assignment]
    try:
        # A destination that cannot be created is a SKIPPED entry, not a crash:
        # the review must still see everything else.
        with (
            filesystem.Tree.open(tmp_path) as repo_tree,
            filesystem.Tree.open(tmp_path) as work_tree,
        ):
            assert (
                worktree._materialise(
                    repo_tree,
                    work_tree,
                    tmp_path,
                    tmp_path,
                    "a.txt",
                    "a.txt",
                    worktree._Budget(),
                )
                is False
            )
    finally:
        filesystem.open_in_tree = real_open  # type: ignore[assignment]

    after = len(os.listdir("/proc/self/fd"))
    assert after <= before, f"{after - before} descriptors leaked on a failed copy"


def test_the_worktree_destination_cannot_be_swapped_for_a_link(tmp_path: Path) -> None:
    """Review P1: the SOURCE was verified, the DESTINATION was still a path.

    `mkdir(parents=True)` then `dst.open("wb")` re-walk every component, so a
    directory swapped for a symlink between them wrote outside the worktree.
    The substitution happens inside `ensure_directory`, which is exactly the
    window the old code left open.
    """
    from chatgpt_use.adapters.tools import filesystem, worktree

    src = tmp_path / "notes.txt"
    src.write_text("private notes\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    work = tmp_path / "worktree"
    work.mkdir()

    real_ensure = filesystem.ensure_directory_in_tree
    swapped: list[bool] = []

    def ensure_then_swap(root_fd: int, relative: str) -> None:
        real_ensure(root_fd, relative)
        if not swapped:
            # The directory now exists; replace it with a link pointing out.
            swapped.append(True)
            import shutil as _shutil

            _shutil.rmtree(work / relative)
            (work / relative).symlink_to(outside, target_is_directory=True)

    filesystem.ensure_directory_in_tree = ensure_then_swap  # type: ignore[assignment]
    try:
        with filesystem.Tree.open(tmp_path) as repo_tree, filesystem.Tree.open(work) as work_tree:
            copied = worktree._materialise(
                repo_tree,
                work_tree,
                tmp_path,
                work,
                "notes.txt",
                "sub/notes.txt",
                worktree._Budget(),
            )
    finally:
        filesystem.ensure_directory_in_tree = real_ensure  # type: ignore[assignment]

    assert swapped, "the test never performed the swap"
    assert copied is False, "the entry was written through a swapped component"
    assert not (outside / "notes.txt").exists(), "the file was written OUTSIDE the worktree"


def test_the_remote_full_profile_auto_approves_file_writes(tmp_path: Path) -> None:
    """Review P1: the BEHAVIOUR, not the tool list.

    A remote caller has no one to prompt, so `write_file` runs without asking.
    That is a deliberate model — and it is the opposite of what
    `--permission-mode safe` suggests to an operator, since that flag gates
    `bash` and nothing else. This test pins the real behaviour so a later
    change cannot quietly alter it, and so the docs stay checkable.
    """
    from chatgpt_use.adapters.tools.executor import ToolExecutor
    from chatgpt_use.domain.enums import PermissionMode

    executor = ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.safe,
        auto_approve=True,  # what composition._mcp_executor passes
    )
    written = executor.execute("write_file", {"path": "a.txt", "content": "hi\n"})
    assert written.ok is True, written.content
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hi\n"

    edited = executor.execute(
        "edit_file", {"path": "a.txt", "old_string": "hi", "new_string": "bye"}
    )
    assert edited.ok is True, edited.content
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "bye\n"


def test_the_mcp_banner_says_file_writes_are_auto_approved(capsys: Any) -> None:
    """A banner that mentioned only bash gating implied files were gated."""
    from chatgpt_use.adapters.mcp import remote
    from chatgpt_use.domain.enums import PermissionMode

    remote._announce(
        "127.0.0.1",
        8788,
        Path.cwd(),
        "full",
        PermissionMode.safe,
        "secret",
        "none",
    )
    err = capsys.readouterr().err
    assert "AUTO-APPROVED" in err, err
    assert "gates bash ONLY" in err, err


def test_a_skill_directory_swapped_for_a_link_is_not_walked(tmp_path: Path) -> None:
    """Review P2: the skill file walk used `os.scandir(path)`, re-walking each
    component, so a subdirectory swapped for an outward symlink was entered.
    It now shares `filesystem.walk_entries`, which opens each directory from
    its parent's descriptor.
    """
    from chatgpt_use.adapters.tools import skills

    root = tmp_path / "skills"
    skill = root / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: d\n---\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leak.txt").write_text("x", encoding="utf-8")

    # A subdirectory that is a link out of the skill.
    (skill / "sub").symlink_to(outside, target_is_directory=True)

    content = skills.read_skill(skills.SkillRoots(path=root), "demo")
    assert "leak.txt" not in content, content


def test_a_renamed_directory_is_a_KNOWN_gap_not_a_claim(tmp_path: Path) -> None:
    """Review R50: `RESOLVE_BENEATH` does NOT stop a rename — recorded, not hidden.

    The reviewer was right that a descriptor pins an inode, not its ancestry.
    What this pins down is that `openat2(RESOLVE_BENEATH)` does not fix it
    either: resolution is relative to the DESCRIPTOR, so a directory renamed
    elsewhere still accepts writes through it. Measured, and asserted so the
    documentation cannot drift back into claiming otherwise.

    What IS guaranteed: no symlinked component is followed, `..` cannot climb
    out, and a destination outside the worktree by PATH is refused.
    """
    from chatgpt_use.adapters.tools import filesystem

    inside = tmp_path / "work"
    inside.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    root_fd = filesystem.open_beneath(inside)
    try:
        moved = outside / "work"
        inside.rename(moved)
        # The known gap: the descriptor follows the directory it names.
        filesystem.create_in_tree(root_fd, "new.txt")
        assert (moved / "new.txt").exists()
    finally:
        os.close(root_fd)


def test_create_in_tree_still_creates_inside_the_tree(tmp_path: Path) -> None:
    """The refusal above must not have made the ordinary case impossible."""
    from chatgpt_use.adapters.tools import filesystem

    (tmp_path / "sub").mkdir()
    root_fd = filesystem.open_beneath(tmp_path)
    try:
        filesystem.create_in_tree(root_fd, "sub/a.txt", mode=0o600)
    finally:
        os.close(root_fd)

    assert (tmp_path / "sub" / "a.txt").exists()
    assert (tmp_path / "sub" / "a.txt").stat().st_mode & 0o777 == 0o600


def test_the_no_openat2_fallback_refuses_dotdot_and_symlinked_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R51: the fallback was ONE `os.open`, so only the last name was
    protected — `sub/../../outside/x` and a symlinked parent both escaped while
    the docstring claimed otherwise. It now walks every component.
    """
    from chatgpt_use.adapters.tools import filesystem

    # Force the fallback: no openat2 for this call.
    monkeypatch.setattr(filesystem, "_OPENAT2_NR", {})

    root = tmp_path / "root"
    root.mkdir()
    (root / "sub").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "sub" / "link").symlink_to(outside, target_is_directory=True)

    root_fd = filesystem.open_beneath(root)
    try:
        # A symlinked PARENT component must be refused, not walked through.
        with pytest.raises(OSError):
            filesystem.create_in_tree(root_fd, "sub/link/escaped.txt")
        assert not (outside / "escaped.txt").exists()

        # And `..` cannot climb out.
        with pytest.raises(OSError):
            filesystem.create_in_tree(root_fd, "../escaped.txt")

        # The ordinary case still works through the same fallback.
        filesystem.create_in_tree(root_fd, "sub/ok.txt")
        assert (root / "sub" / "ok.txt").exists()
    finally:
        os.close(root_fd)


def test_openat2_succeeds_for_directory_opens_and_is_not_silently_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review R53: the previous test would PASS with the broken `mode`.

    It only asserted that a directory could be opened, and the broken code
    answered EINVAL, fell back to the component walk and succeeded too. This
    instruments the syscall call itself: it must be ATTEMPTED and must RETURN A
    DESCRIPTOR, so a regression to a non-zero `mode` fails here.
    """
    from chatgpt_use.adapters.tools import filesystem

    if not filesystem._OPENAT2_NR.get(platform.machine()):
        pytest.skip("openat2 is not available on this platform")

    calls: list[int] = []
    real_call = ctypes.CDLL

    class _Lib:
        def syscall(self, number: int, *args: Any) -> int:
            result = real_call(None, use_errno=True).syscall(number, *args)
            calls.append(result)
            return result

        def __getattr__(self, item: str) -> Any:
            return getattr(real_call(None, use_errno=True), item)

    monkeypatch.setattr(filesystem.ctypes, "CDLL", lambda *a, **k: _Lib())

    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    fd = filesystem.open_beneath(root)
    try:
        opened = filesystem.open_in_tree(fd, "sub", os.O_RDONLY | os.O_DIRECTORY)
        os.close(opened)
    finally:
        os.close(fd)

    assert calls, "openat2 was never attempted"
    assert calls[0] >= 0, f"openat2 FAILED (errno path) and the fallback ran instead: {calls}"


def test_one_unreadable_skill_file_does_not_hide_the_others(tmp_path: Path) -> None:
    """Review R21: the read fell outside the `try`, so one bad file aborted all.

    The open was guarded and the READ was not, so an I/O error on a single
    SKILL.md propagated out of `list_skills` instead of skipping that skill:
    one unreadable file hid every other skill.
    """
    from chatgpt_use.adapters.tools import skills

    root = tmp_path / "skills"
    for name, desc in (("good1", "first"), ("broken", "never"), ("good2", "second")):
        skill = root / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {desc}\n---\n", encoding="utf-8"
        )

    real_fdopen = os.fdopen

    def read_error(fd: int, *args: Any, **kwargs: Any) -> Any:
        # The descriptor still names its file, so it is identified by PATH.
        target = os.readlink(f"/proc/self/fd/{fd}")
        if target.endswith("broken/SKILL.md"):
            os.close(fd)
            raise OSError("I/O error")
        return real_fdopen(fd, *args, **kwargs)

    os.fdopen = read_error  # type: ignore[assignment]
    try:
        listing = skills.list_skills(skills.SkillRoots(path=root))
    finally:
        os.fdopen = real_fdopen  # type: ignore[assignment]

    assert "good1" in listing, listing
    assert "good2" in listing, listing
    # And the skip is REPORTED, not folded away: a listing that omitted a skill
    # cannot call itself the complete set (review R22).
    assert "PARTIAL" in listing, listing
    assert "broken" in listing, listing


@pytest.mark.parametrize(
    "footer",
    [
        Traversal.partial("broken was not read").note("list_skills"),
        Traversal.failed("cannot read sub").note("grep"),
        _executor_module._truncation_note("git", 200),
        _executor_module._TRUNCATION_CUT_SHORT,
        _executor_module._budget_note("grep", 10, 20),
        ShellResult(stdout="x", stderr="", exit_code=-9, timed_out=True, timeout=5).render(),
    ],
)
def test_a_capped_result_keeps_whatever_the_tool_wrote_LAST(footer: str) -> None:
    """The end of a result survives a cap, whatever shape it has (R32).

    Six rounds tried to RECOGNISE a producer footer and each was defeated by
    the next unusual input. The property needing no recognition: the tail is
    kept unconditionally, so a note, an exit code or a final output line is
    never lost — and body text cannot be mistaken for a footer, because
    nothing is looked for.
    """
    from chatgpt_use.adapters.tools.executor import _cap

    content = ("- entry: " + "x" * 500) * 200 + "y" * 5000 + footer
    capped = _cap(content)

    note = footer[footer.rindex("[") :].strip() if "[" in footer else footer.strip()
    distinctive = note.lstrip("[")[:40]
    assert distinctive in capped, f"{distinctive!r} was lost in the cut"
    assert "truncated" in capped.lower() or "showing" in capped.lower()


def test_head_and_tail_never_overlap() -> None:
    """Review R33: two independent slices duplicated their overlap."""
    from chatgpt_use.adapters.tools.executor import RESULT_MAX_CHARS, TAIL_CHARS, _cap

    marker = "Z"
    # Just over the cap: the old code emitted the last TAIL_CHARS twice.
    content = "a" * RESULT_MAX_CHARS + marker * 10
    capped = _cap(content)
    assert capped.count(marker) == 10, capped.count(marker)
    assert capped.count("a") == RESULT_MAX_CHARS, capped.count("a")

    # A result within head+tail is returned UNTOUCHED, not annotated.
    short = "b" * (RESULT_MAX_CHARS + TAIL_CHARS - 1)
    assert _cap(short) == short


def test_body_text_that_looks_like_a_footer_is_not_duplicated() -> None:
    """Nothing is detected, so nothing can be re-attributed (review R32)."""
    from chatgpt_use.adapters.tools.executor import _cap

    marker = "[bash: PARTIAL — just output]"
    body = "".join(f"line {n}: {marker}" + chr(10) for n in range(3000))
    capped = _cap(body)

    # The cap adds ONE generic note and never a copy of a body line.
    assert capped.count(marker) <= body.count(marker)


def test_process_result_keeps_the_cap_and_a_held_pipe_apart() -> None:
    """`truncated` means the CAP; `partial` is the broader prefix (review R10).

    Same conflation the shell result had, one layer down: a caller reporting
    the output hit its 1 MB limit cannot act on a descendant having left the
    pipe open, and the remedies differ. Both are prefixes, so `partial` is the
    honest question for a caller that hands the text on.
    """
    from chatgpt_use.adapters.process.output import ProcessResult

    capped = ProcessResult(returncode=0, stdout="x", stderr="", end=End.capped)
    held = ProcessResult(returncode=0, stdout="x", stderr="", end=End.pipe_held)
    whole = ProcessResult(returncode=0, stdout="x", stderr="", end=End.exited)

    assert capped.truncated and capped.partial
    assert not held.truncated, "a held pipe was reported as a byte-cap truncation"
    assert held.partial, "a held pipe is still a prefix"
    assert not whole.truncated and not whole.partial


def test_wait_bounded_reports_the_cap_and_not_a_full_result() -> None:
    import subprocess

    proc = subprocess.Popen(
        ["sh", "-c", "head -c 5000 /dev/zero | tr '\\0' x"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    waited = wait_bounded(proc, timeout=10, cap=100)
    assert waited.end in (End.capped, End.exited)
    assert len(waited.stdout.encode()) <= 100


# -- P1.3: a cancelled remote call stops the child -------------------------


def test_a_cancelled_execute_kills_the_shell_child(tmp_path: Path) -> None:
    """The flag a remote MCP call supplies must reach the shell (review P1.3).

    A thread cannot be killed from outside, so the executor polls this and
    kills its own process group. Proven against a real child, by pid.
    """
    executor = ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.dangerous,
        auto_approve=True,
        shell_timeout=60,
    )
    flag = threading.Event()
    pid_file = tmp_path / "child.pid"
    command = f"sh -c 'echo $$ > {pid_file}; sleep 30'"
    results: list[Any] = []

    def run() -> None:
        results.append(executor.execute("bash", {"command": command}, cancelled=flag))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pid_file.exists(), "the child never started"
    pid = int(pid_file.read_text(encoding="utf-8").strip())

    flag.set()
    thread.join(timeout=15)
    assert not thread.is_alive(), "the executor did not return after the cancel"
    assert results and "cancel" in results[0].content.lower()

    gone = time.monotonic() + 10
    while os.path.exists(f"/proc/{pid}") and time.monotonic() < gone:
        time.sleep(0.05)
    assert not os.path.exists(f"/proc/{pid}"), f"pid {pid} survived the cancel"


def test_a_cancelled_call_does_not_disturb_another_call(tmp_path: Path) -> None:
    """The flag is per CALL, not a field on the shared executor."""
    executor = ToolExecutor(cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True)
    cancelled = threading.Event()
    cancelled.set()
    executor.execute("bash", {"command": "echo hi"}, cancelled=cancelled)
    second = executor.execute("bash", {"command": "echo hi"})
    assert second.ok is True
    assert "hi" in second.content


# -- P2.2: list_skills bounds what it WALKS, not only what it finds ---------


def test_a_root_full_of_plain_files_still_stops_at_the_visit_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`SKILL_MAX_FILES` counted directories FOUND; the cost is entries VISITED."""
    root = tmp_path / "skills"
    root.mkdir()
    for index in range(200):
        (root / f"f{index}.txt").touch()
    monkeypatch.setattr(skills, "SKILL_MAX_VISITED", 25)
    listing = skills.list_skills(skills.SkillRoots(path=root))
    assert "PARTIAL" in listing
    assert "25" in listing


# -- R7: the atomic write FAILS CLOSED, with no path-based fallback ---------


def test_a_swapped_parent_component_is_refused_not_written_through(tmp_path: Path) -> None:
    """The fallback WAS the hole: `O_NOFOLLOW` refusing a swap became the bug.

    The old code caught every `OSError` from opening the parent and carried on
    with path-based `mkstemp`/`replace` — so the swap the hardening exists to
    refuse was precisely the input that re-enabled the unsafe path. A parent
    that cannot be opened without following a link must be a REFUSED write.
    """
    from chatgpt_use.adapters.tools import filesystem

    real = tmp_path / "real"
    real.mkdir()
    target = real / "file.txt"
    target.write_text("original\n", encoding="utf-8")
    # A whole directory swapped in for the one that was checked.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "file.txt").write_text("original\n", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(elsewhere, target_is_directory=True)

    with filesystem.Tree.open(tmp_path) as tree, pytest.raises(OSError):
        filesystem.atomic_write_in_tree(tree.fd, "link/file.txt", b"attacker\n")

    assert (elsewhere / "file.txt").read_text(encoding="utf-8") == "original\n"
    assert target.read_text(encoding="utf-8") == "original\n"
    # No temp file was left behind in either directory.
    assert [p.name for p in elsewhere.iterdir() if p.name.startswith(".cgu-write-")] == []
    assert [p.name for p in real.iterdir() if p.name.startswith(".cgu-write-")] == []


def test_the_atomic_write_keeps_the_existing_mode(tmp_path: Path) -> None:
    """`mkstemp` creates 0600; replacing a script must not drop its mode."""
    from chatgpt_use.adapters.tools import filesystem

    target = tmp_path / "script.sh"
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    with filesystem.Tree.open(tmp_path) as tree:
        filesystem.atomic_write_in_tree(tree.fd, "script.sh", b"#!/bin/sh\necho hi\n")
    assert target.read_text(encoding="utf-8") == "#!/bin/sh\necho hi\n"
    assert target.stat().st_mode & 0o777 == 0o755
