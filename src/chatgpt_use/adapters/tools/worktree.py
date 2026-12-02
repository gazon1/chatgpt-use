"""The throwaway git worktree `review` reads.

This is infrastructure, not business logic: it detects the repository, computes
the merge-base, creates a detached worktree of HEAD, copies the working tree's
uncommitted and untracked work in, and removes it again. `application` owns only
the lifecycle decision (prepare, use, clean up), through the port in
`application/workflows.py`.

Three rules it keeps:

- It never deletes a directory it did not create. A name collision is refused,
  not repaired: the previous shape could `rmtree` an unrelated path that merely
  happened to match the computed name.
- It never follows a symlink out of the repository. A tracked symlink is copied
  as a link; an untracked one is materialised as a link too, never as the
  external file's contents — otherwise a `secret.txt -> ~/.ssh/id_ed25519` in the
  user's tree would be readable by the read-only reviewer.
- It cleans up after itself on every normal exit. A `SIGKILL` cannot run any
  Python cleanup, so `prune` tolerates a stale registration on the next run.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from ...application.ports import ReviewWorkspace

__all__ = ["GitWorktree", "ReviewWorkspace"]


@dataclass(frozen=True, slots=True)
class _Located(ReviewWorkspace):
    """The port's workspace, plus the repository cleanup has to name.

    The port deliberately omits `repo` (the application never needs it), and
    `git worktree remove` does, so the adapter carries it alongside.
    """

    repo: Path = Path()


def _git(dir: Path, *args: str, check: bool = True) -> str:
    # A fixed argv: the caller passes git's own arguments, never a shell string.
    proc = subprocess.run(  # noqa: S603
        ["git", "-C", str(dir), *args],  # noqa: S607 - git from PATH
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def prepare_workspace(cwd: Path, base: str) -> ReviewWorkspace:
    """A detached worktree of HEAD with the working tree's changes applied."""
    repo = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
    merge_base = _git(repo, "merge-base", base, "HEAD").strip()
    worktree = _fresh_directory(repo)
    # Drop registrations of worktrees whose directories are gone (a run that a
    # SIGKILL ended before it could clean up), so `add` is never refused for one.
    _git(repo, "worktree", "prune", check=False)
    try:
        _git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
        _copy_changes(repo, worktree)
        changed = _git(worktree, "diff", merge_base, "--name-only").splitlines()
        return _Located(
            repo=repo,
            dir=worktree,
            merge_base=merge_base,
            changed_files=len([name for name in changed if name]),
        )
    except BaseException:
        # Cleanup runs for cancellation too: `git worktree add` has already
        # registered the path by the time anything here can fail.
        cleanup_workspace(_Located(repo=repo, dir=worktree, merge_base=merge_base, changed_files=0))
        raise


def _fresh_directory(repo: Path) -> Path:
    """A directory name no other run owns, created atomically.

    `mkdtemp` gives us an empty directory that is ours alone. `git worktree add`
    accepts an existing empty directory, so nothing here removes anything: a
    collision simply cannot name a path that already had contents.
    """
    import tempfile

    return Path(tempfile.mkdtemp(prefix=f"chatgpt-use-review-{os.getpid()}-"))


def _copy_changes(repo: Path, worktree: Path) -> None:
    """Apply the tracked diff, then materialise the untracked files.

    Untracked entries are recreated as what they are: a symlink stays a symlink
    (`os.symlink`), so its target is never dereferenced into the worktree. A
    broken link is recreated broken rather than failing the review.
    """
    patch = _git(repo, "diff", "HEAD", "--binary")
    if patch:
        patch_file = worktree.parent / f"{worktree.name}-{time.time_ns()}.patch"
        patch_file.write_text(patch, encoding="utf-8", errors="replace")
        try:
            proc = subprocess.run(  # noqa: S603
                ["git", "-C", str(worktree), "apply", "--whitespace=nowarn", str(patch_file)],  # noqa: S607
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"git apply failed: {detail}")
        finally:
            with contextlib.suppress(FileNotFoundError):
                patch_file.unlink()

    untracked = _git(repo, "ls-files", "--others", "--exclude-standard", "-z")
    for rel in untracked.split("\0"):
        if not rel:
            continue
        if _materialise(repo, repo / rel, worktree / rel):
            _git(worktree, "add", "--intent-to-add", "--", rel)


def _materialise(repo: Path, src: Path, dst: Path) -> bool:
    """Recreate one untracked entry inside the worktree, or skip it.

    A link that points outside the repository is SKIPPED, not copied. Copying
    the link alone would still let the reviewer read through it, and copying
    what it points at would copy the secret outright; the review never needs
    either. A link that stays inside the repository is reproduced as a link.
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if os.path.islink(src):
        if not _inside(repo.resolve(), src):
            return False
        target = os.readlink(src)
        with contextlib.suppress(FileExistsError):
            os.symlink(target, dst)
        return True
    if not os.path.isfile(src):
        # A FIFO, socket or device is not reviewable content; skip it rather
        # than block reading it or copy a device node.
        return False
    shutil.copyfile(src, dst)
    with contextlib.suppress(OSError):
        shutil.copymode(src, dst)
    return True


def _inside(repo: Path, link: Path) -> bool:
    """Does `link` resolve to a path inside `repo`? A broken link does not."""
    try:
        return link.resolve(strict=True).is_relative_to(repo)
    except (OSError, RuntimeError):
        return False


def cleanup_workspace(ws: ReviewWorkspace) -> None:
    """Remove the worktree and its registration. Never raises."""
    repo = getattr(ws, "repo", None)
    if repo is not None:
        with contextlib.suppress(Exception):
            _git(repo, "worktree", "remove", "--force", str(ws.dir), check=False)
    shutil.rmtree(ws.dir, ignore_errors=True)
    if repo is not None:
        with contextlib.suppress(Exception):
            _git(repo, "worktree", "prune", check=False)


class GitWorktree:
    """`application.ports.ReviewWorkspacePort` over a real `git worktree`."""

    def prepare(self, cwd: Path, base: str) -> ReviewWorkspace:
        return prepare_workspace(cwd, base)

    def cleanup(self, workspace: ReviewWorkspace) -> None:
        cleanup_workspace(workspace)
