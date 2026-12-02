"""Temporary isolated git worktree for `review`.

The review must never mutate the user's working tree. It inspects the change
against a base ref in a throwaway worktree; uncommitted/untracked work is
copied in for review.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

__all__ = ["ReviewWorkspace", "cleanup_workspace", "prepare_workspace"]


@dataclass(frozen=True, slots=True)
class ReviewWorkspace:
    repo: Path
    dir: Path
    merge_base: str
    changed_files: int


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
    repo = Path(_git(cwd, "rev-parse", "--show-toplevel").strip())
    merge_base = _git(repo, "merge-base", base, "HEAD").strip()
    nanos = time.time_ns()
    dir = Path(tempfile.gettempdir()) / f"chatgpt-use-review-{os.getpid()}-{nanos}"
    if dir.exists():
        shutil.rmtree(dir, ignore_errors=True)
    _git(repo, "worktree", "prune", check=False)
    _git(repo, "worktree", "add", "--detach", str(dir), "HEAD")
    try:
        _copy_changes(repo, dir)
        changed = _git(dir, "diff", merge_base, "--name-only").splitlines()
        return ReviewWorkspace(
            repo=repo,
            dir=dir,
            merge_base=merge_base,
            changed_files=len([name for name in changed if name]),
        )
    except Exception:
        cleanup_workspace(
            ReviewWorkspace(repo=repo, dir=dir, merge_base=merge_base, changed_files=0)
        )
        raise


def _copy_changes(repo: Path, dir: Path) -> None:
    patch = _git(repo, "diff", "HEAD", "--binary")
    if patch:
        patch_file = (
            Path(tempfile.gettempdir()) / f"chatgpt-use-review-{os.getpid()}-{time.time_ns()}.patch"
        )
        patch_file.write_text(patch, encoding="utf-8", errors="replace")
        try:
            proc = subprocess.run(  # noqa: S603
                ["git", "-C", str(dir), "apply", "--whitespace=nowarn", str(patch_file)],  # noqa: S607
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
        src = repo / rel
        dst = dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        _git(dir, "add", "--intent-to-add", "--", rel)


def cleanup_workspace(ws: ReviewWorkspace) -> None:
    _git(ws.repo, "worktree", "remove", "--force", str(ws.dir), check=False)
    shutil.rmtree(ws.dir, ignore_errors=True)
    _git(ws.repo, "worktree", "prune", check=False)
