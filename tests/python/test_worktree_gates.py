"""The gates issue #53 asks for, decided against real git.

The review worktree is the isolation the whole feature rests on: the reviewer
reads a throwaway checkout of the user's repository, and the user's tree, its
index and everything outside the repository must survive that. These tests
cover the promises that decide whether the isolation holds — a name collision
is refused, a link is never dereferenced, a socket is never opened, an odd
filename is counted, a stale registration is pruned, and the worktree is gone
after every exit.

Everything here is offline and uses real local git in a temporary repository.
Nothing is mocked: a mocked git would pass while proving nothing about the
behaviour under test.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import os
import re
import shutil
import socket
import tempfile
import tomllib
from collections.abc import AsyncGenerator, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.git.command import GitError
from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.requests import ReviewRequest
from chatgpt_use.domain.errors import RequestStatus

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def repo(tmp_path: Path, git: Callable[..., str]) -> Path:
    """A repository with one commit and a clean 'feature' branch on top."""
    root = tmp_path / "repo"
    root.mkdir()
    git("init", "-q", "-b", "main", str(root), cwd=tmp_path)
    git("config", "user.email", "t@example.com", cwd=root)
    git("config", "user.name", "T", cwd=root)
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", ".", cwd=root)
    git("commit", "-qm", "first", cwd=root)
    git("checkout", "-q", "-b", "feature", cwd=root)
    return root


#: A CI runner label and the platform it runs on.
_RUNNER_PLATFORM = {
    "ubuntu-latest": "Linux",
    "macos-latest": "macOS",
    "windows-latest": "Windows",
}

#: The last part of a trove classifier, and the platform it names.
_CLASSIFIER_PLATFORM = {
    "linux": "Linux",
    "macos": "macOS",
    "windows": "Windows",
}


def _declared_platforms() -> set[str]:
    """The platforms the package says it supports."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    found = set()
    for classifier in data["project"].get("classifiers", []):
        if not classifier.startswith("Operating System ::"):
            continue
        name = classifier.rsplit("::", 1)[-1].strip().lower()
        if name in _CLASSIFIER_PLATFORM:
            found.add(_CLASSIFIER_PLATFORM[name])
    return found


def _ci_platforms() -> set[str]:
    """The platforms the CI matrix actually runs the suite on."""
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    found = set()
    for labels in re.findall(r"os:\s*\[([^\]]*)\]", workflow):
        for label in labels.split(","):
            label = label.strip().strip("'\"")
            if label in _RUNNER_PLATFORM:
                found.add(_RUNNER_PLATFORM[label])
    return found


def _symlink(target: Path, link: Path) -> None:
    """A symlink, or a skip: a platform that cannot make one cannot be judged."""
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("symlinks are not available here")


# -- 1: a name collision is refused, never repaired -------------------------


def test_a_colliding_directory_is_refused_and_never_used(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directory the worktree would occupy already exists: refuse it.

    'prepare_workspace' reserves its directory with 'mkdtemp', so a collision
    cannot normally happen. The reservation is what has to hold, so it is
    forced here: the path already exists, with contents of its own.

    Two things have to hold: the preparation refuses the path, and the refusal
    costs the pre-existing contents nothing. A refusal that cleaned up after
    itself by removing the colliding directory would delete data it never
    owned.
    """
    existing = repo.parent / "collide"
    existing.mkdir()
    (existing / "precious.txt").write_text("PRECIOUS\n", encoding="utf-8")

    real_mkdtemp = tempfile.mkdtemp

    def _fake_mkdtemp(*args: Any, **kwargs: Any) -> str:
        prefix = kwargs.get("prefix") or (args[0] if args else "")
        if prefix.startswith("chatgpt-use-review-"):
            return str(existing)
        return real_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", _fake_mkdtemp)

    with pytest.raises(GitError):
        worktree.prepare_workspace(repo, "main")

    listed = git_worktrees(repo)
    assert str(existing) not in listed, "the colliding path was taken as a worktree"
    assert (existing / "precious.txt").exists(), "the refusal deleted pre-existing contents"
    assert (existing / "precious.txt").read_text(encoding="utf-8") == "PRECIOUS\n"


def test_a_failed_marker_leaves_no_directory_behind(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reserved directory goes with the failure that could not record it.

    The marker names the directory's identity, and the cleanup reads it
    back before it removes anything. A marker that could not be written
    leaves a directory that no cleanup owns — so the directory goes with
    the failure instead of staying in the temporary directory for ever.
    """

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("the marker could not be written")

    monkeypatch.setattr(worktree, "_write_owner_marker", _boom)

    def _reserved() -> set[str]:
        # The name carries the pid of the process that made it, so another
        # suite running at the same time — another worktree of this
        # repository — is not mistaken for a leftover of this call.
        prefix = f"chatgpt-use-review-{os.getpid()}-"
        return {name for name in os.listdir(tempfile.gettempdir()) if name.startswith(prefix)}

    before = _reserved()
    with pytest.raises(OSError):
        worktree.prepare_workspace(repo, "main")

    assert _reserved() == before, "the failed preparation left a directory behind"


def git_worktrees(repo: Path) -> str:
    """The registrations git holds for this repository."""
    import subprocess

    return subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


# -- 2: a broken link stays a link ------------------------------------------


def test_an_untracked_broken_symlink_is_carried_as_a_link(repo: Path) -> None:
    """A link that points at nothing is recreated as a link, not skipped.

    A skipped broken link is a hole in the review: the reviewer sees a tree
    that is not the user's tree. A link recreated as a FILE would be worse:
    the copy would either fail or capture the wrong contents.
    """
    _symlink(repo / "does-not-exist", repo / "dangling.txt")

    ws = worktree.prepare_workspace(repo, "main")
    try:
        carried = ws.dir / "dangling.txt"
        assert carried.is_symlink(), "a broken link must be carried as a link"
        assert not carried.exists(), "its target must still be missing"
        assert os.readlink(carried) == "does-not-exist"
    finally:
        worktree.cleanup_workspace(ws)


# -- 3: a link out of the repository stays out ------------------------------


def test_a_symlinked_directory_outside_the_repository_is_not_materialised(
    repo: Path,
) -> None:
    """A directory replaced by a link outward must not bring its contents in.

    The link is skipped, and so is a link NESTED inside a directory: the
    directory is created in the worktree, but nothing that lives outside the
    repository is copied through it.
    """
    outside = repo.parent / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET-VALUE\n", encoding="utf-8")

    directory = repo / "escape"
    directory.mkdir()
    (directory / "secret.txt").write_text("SECRET-VALUE\n", encoding="utf-8")
    shutil.rmtree(directory)
    _symlink(outside, directory)

    nested = repo / "nested"
    nested.mkdir()
    _symlink(outside, nested / "escape")

    ws = worktree.prepare_workspace(repo, "main")
    try:
        assert "escape" in ws.excluded, "the outward link was not reported as skipped"
        assert not (ws.dir / "escape").exists()
        assert not (ws.dir / "nested" / "escape").exists()
        leaked = [
            path
            for path in ws.dir.rglob("*")
            if path.is_file()
            and "SECRET-VALUE" in path.read_text(encoding="utf-8", errors="ignore")
        ]
        assert leaked == [], f"the secret reached the worktree: {leaked}"
    finally:
        worktree.cleanup_workspace(ws)


# -- 4: a socket is never opened --------------------------------------------


def test_a_socket_entry_is_skipped_without_being_opened(repo: Path) -> None:
    """A unix socket in the working tree is not reviewable content.

    Opening a socket path is not a read: it fails, and for a FIFO it blocks
    for ever. The preparation must not stall on one, and the socket in the
    user's tree must be left alone.
    """
    if not hasattr(socket, "AF_UNIX"):
        pytest.skip("unix sockets are not available here")
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(repo / "peer.sock"))
    try:
        ws = worktree.prepare_workspace(repo, "main")
        try:
            assert not (ws.dir / "peer.sock").exists(), "a socket was carried into the worktree"
            assert (repo / "peer.sock").exists(), "the socket in the user's tree was touched"
        finally:
            worktree.cleanup_workspace(ws)
    finally:
        server.close()


# -- 5: odd filenames are carried and counted --------------------------------


@pytest.mark.parametrize("name", ["with space.txt", "ünïcodeé.txt", "tab\tname.txt"])
def test_a_filename_with_spaces_unicode_or_tabs_is_carried_and_counted(
    repo: Path, name: str
) -> None:
    """The count is NUL-delimited, so an odd name is one change, not many.

    'splitlines()' would split a name that contains a newline; the count here
    comes from git's NUL-delimited answer, and a name with a space, a
    non-ASCII character or a tab must survive both the copy and the count.
    """
    (repo / name).write_text("x\n", encoding="utf-8")

    ws = worktree.prepare_workspace(repo, "main")
    try:
        assert (ws.dir / name).exists(), f"{name!r} was not carried into the worktree"
        assert ws.changed_files == 1, f"{name!r} was not counted as one change"
    finally:
        worktree.cleanup_workspace(ws)


# -- 6: an untracked file is an intent-to-add in real git -------------------


def test_an_untracked_file_is_carried_as_an_intent_to_add(
    repo: Path, git: Callable[..., str]
) -> None:
    """The worktree shows the untracked file to git, not only to the reviewer.

    '--intent-to-add' is what makes 'git diff' in the worktree list a file
    that was never committed. This is checked with real git, because the
    claim is about what git itself reports.
    """
    (repo / "fresh.txt").write_text("fresh\n", encoding="utf-8")

    ws = worktree.prepare_workspace(repo, "main")
    try:
        listed = git("diff", "--name-only", "-z", cwd=ws.dir)
        assert "fresh.txt" in listed.split("\0"), listed
        assert "fresh.txt" in git("status", "--porcelain", cwd=ws.dir)
    finally:
        worktree.cleanup_workspace(ws)


# -- 7: a stale registration is pruned --------------------------------------


def test_a_stale_worktree_registration_is_pruned_by_the_next_prepare(
    repo: Path, git: Callable[..., str]
) -> None:
    """A run that was killed cannot clean up; the next run must.

    The directory goes and the registration stays — what a SIGKILL leaves
    behind. The next preparation prunes it, so the stale path cannot keep
    the repository's worktree list full of names that no longer exist.
    """
    stale = repo.parent / "stale"
    git("worktree", "add", "--detach", str(stale), "HEAD", cwd=repo)
    shutil.rmtree(stale)
    assert str(stale) in git_worktrees(repo), "the stale registration is gone too early"

    ws = worktree.prepare_workspace(repo, "main")
    try:
        assert str(stale) not in git_worktrees(repo), "the stale registration was not pruned"
    finally:
        worktree.cleanup_workspace(ws)


# -- 8: every exit removes the worktree -------------------------------------


@dataclass
class _ExplodingTurn:
    """A turn that fails the way a broken connector does: not an 'AppError'."""

    async def run(self, message: str, *, budget: float | None = None, images: Any = ()) -> str:
        del message, budget, images
        raise RuntimeError("the turn exploded")


@dataclass
class _Session:
    turn: Any

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        raise NotImplementedError


class _Channel:
    """A channel that holds one session and nothing else."""

    def __init__(self, session: _Session) -> None:
        self.session = session

    def hold(self) -> Any:
        @contextlib.asynccontextmanager
        async def _hold() -> AsyncGenerator[Any]:
            yield self.session

        return _hold()


def _factory(channel: _Channel) -> Callable[[Any], _Channel]:
    def build(options: Any) -> _Channel:
        del options
        return channel

    return build


_SPECS = [{"name": "read_file", "description": "read", "input_schema": {"type": "object"}}]


def test_a_plain_exception_during_the_review_removes_the_worktree(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure that is not an 'AppError' still leaves no worktree behind.

    The cleanup is in a 'finally', so it does not matter what the exception
    was — but the exception type is the part that was not proved yet.
    """
    monkeypatch.chdir(repo)
    seen: list[Path] = []

    class _Executor:
        """A runner that owns nothing, so closing it is a no-op."""

        def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> Any:
            raise AssertionError("no tool may run")

        def close(self) -> bool:
            return True

    def _executor(**kwargs: Any) -> Any:
        seen.append(kwargs["cwd"])
        return _Executor()

    outcome = asyncio.run(
        workflows.run_review(
            ReviewRequest(base="main"),
            channel_factory=_factory(_Channel(_Session(_ExplodingTurn()))),
            tool_executor=_executor,
            specs_for_profile=lambda profile: _SPECS,
            workspace=worktree.GitWorktree(),
            say=lambda _line: None,
        )
    )

    assert outcome.status is RequestStatus.failed
    assert seen, "the review never reached the tool executor"
    assert not seen[0].exists(), "a plain exception still leaves the worktree behind"


# -- 9: two preparations do not collide -------------------------------------


def test_two_concurrent_preparations_get_separate_worktrees(repo: Path) -> None:
    """Two reviews at once get two directories, and one cleanup keeps both alive.

    The names are made by 'mkdtemp', so they cannot be equal; what has to be
    shown is that cleaning one up does not take the other with it.
    """
    with ThreadPoolExecutor(max_workers=2) as pool:
        prepared = list(pool.map(lambda _index: worktree.prepare_workspace(repo, "main"), range(2)))
    first, second = prepared
    try:
        assert first.dir != second.dir, "two preparations shared one directory"
        assert first.dir.exists() and second.dir.exists()

        worktree.cleanup_workspace(first)
        assert not first.dir.exists()
        assert second.dir.exists(), "one cleanup removed the other worktree"
    finally:
        worktree.cleanup_workspace(first)
        worktree.cleanup_workspace(second)


# -- 10: a symlinked ancestor carries nothing --------------------------------


def test_a_symlinked_ancestor_cannot_carry_a_file_out_of_the_repository(tmp_path: Path) -> None:
    """A path whose ANCESTOR is a link out of the repository carries nothing.

    The public path cannot produce this case — git never lists a file under a
    symlinked directory — so the guarantee is asserted where it is enforced:
    the materialisation opens the source one component at a time, and refuses
    to follow a link in a parent component.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET-VALUE\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "escape").symlink_to(outside, target_is_directory=True)

    root = tmp_path / "worktree"
    root.mkdir()
    from chatgpt_use.adapters.tools import filesystem

    with filesystem.Tree.open(repo) as repo_tree, filesystem.Tree.open(root) as work_tree:
        carried = worktree._materialise(
            repo_tree,
            work_tree,
            repo,
            root,
            "escape/secret.txt",
            "escape/secret.txt",
            worktree._Budget(),
        )

    assert carried is False, "a path under a symlinked ancestor was carried"
    leaked = [
        path
        for path in root.rglob("*")
        if path.is_file() and "SECRET-VALUE" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert leaked == [], f"the secret reached the worktree: {leaked}"


# -- 11: the platform scope of these gates is explicit -----------------------


def test_the_platform_specific_cases_are_gated_with_an_explicit_reason() -> None:
    """The platform scope of the gates is the project's, and it is stated.

    #53 asks for the integration tests to run on Linux, macOS and Windows. The
    project supports one platform today, and #68 is the issue that decides
    the rest — so what this branch owes is that the scope is not a guess: the
    CI matrix covers exactly the platforms the package declares, and a
    capability gate never skips without saying why.
    """
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    bare = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "skip"
        and not node.args
        and not node.keywords
    ]
    assert not bare, "a capability gate skips without saying why"

    declared = _declared_platforms()
    covered = _ci_platforms()
    assert declared, "the package declares no supported platform"
    assert covered, "CI runs on no platform"
    assert declared == covered, (
        f"the package declares {sorted(declared)}, but CI runs on {sorted(covered)}"
    )
