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
import stat
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from ...application.ports import ReviewWorkspace
from ..git.command import GIT_OUTPUT_CAP, GitError, GitFacade, GitOutput
from . import filesystem

__all__ = ["UNTRACKED_MAX_BYTES", "GitWorktree", "ReviewWorkspace"]

#: How much untracked content the review workspace will copy. Reviewing a
#: working tree is meant to cover source changes; an uncommitted multi-gigabyte
#: artifact is neither reviewable nor something to copy into a temp directory.
#: Reaching it refuses the review with a message, rather than pretending the
#: change was covered.
UNTRACKED_MAX_BYTES = 200_000_000


@dataclass(frozen=True, slots=True)
class _Located(ReviewWorkspace):
    """The port's workspace, plus the repository cleanup has to name.

    The port deliberately omits `repo` (the application never needs it), and
    `git worktree remove` does, so the adapter carries it alongside.
    """

    repo: Path = Path()


def prepare_workspace(
    cwd: Path, base: str, *, cancelled: threading.Event | None = None
) -> ReviewWorkspace:
    """A detached worktree of HEAD with the working tree's changes applied.

    Discovery and the merge-base come from the git facade (`adapters/git`); the
    worktree commands and the binary patch go through its bounded wrapper. No
    `Repo` object leaves that module.

    `cancelled` reaches EVERY git command here, discovery included (review R8).
    Preparing a worktree copies the working tree, so on a large change it is the
    longest part of a review; leaving it uncancelled meant a cancelled review
    kept copying for up to a minute per command, racing the cleanup that was
    trying to delete the directory those commands still used. Cleanup itself is
    deliberately NOT cancelled: cancellation must not be able to prevent the
    worktree from being removed.
    """
    git = GitFacade.discover(cwd, cancelled=cancelled)
    repo = git.root
    merge_base = git.merge_base(base, cancelled=cancelled)
    worktree = _fresh_directory(repo)
    # EVERYTHING after the directory exists is inside the `try` (review R9).
    # `prune` used to run before it: the directory was already on disk, so a
    # cancellation there — or any error — raised past the cleanup and left an
    # empty `chatgpt-use-review-*` in the temp directory for ever, invisible to
    # git's registry because no worktree had been added yet.
    try:
        # Drop registrations of worktrees whose directories are gone (a run
        # that a SIGKILL ended before it could clean up), so `add` is never
        # refused for one.
        git.run("worktree", "prune", check=False, cancelled=cancelled)
        git.run("worktree", "add", "--detach", str(worktree), "HEAD", cancelled=cancelled)
        # The two roots are HELD for the whole copy: every file is named
        # relative to a descriptor, so a component swapped for a symlink in the
        # middle of the copy cannot move the copy out of the tree.
        with filesystem.Tree.open(repo) as repo_tree, filesystem.Tree.open(worktree) as work_tree:
            excluded = _copy_changes(git, repo, worktree, repo_tree, work_tree, cancelled=cancelled)
        # `-z` and a NUL split: a git path may contain a newline, so
        # `splitlines()` would undercount a file whose name has one.
        changed = git.run(
            "diff", merge_base, "--name-only", "-z", cwd=worktree, cancelled=cancelled
        ).stdout
        names = tuple(name for name in changed.split("\0") if name)
        return _Located(
            repo=repo,
            dir=worktree,
            merge_base=merge_base,
            changed_files=len(names),
            changed_paths=names,
            excluded=excluded,
        )
    except BaseException:
        # Cleanup runs for cancellation too: `git worktree add` has already
        # registered the path by the time anything here can fail.
        _cleanup_located(git, worktree)
        raise


def _fresh_directory(repo: Path) -> Path:
    """A directory name no other run owns, created atomically.

    `mkdtemp` gives us an empty directory that is ours alone. `git worktree add`
    accepts an existing empty directory, so nothing here removes anything: a
    collision simply cannot name a path that already had contents.

    The reservation is recorded next to the directory, in a marker file that
    names the directory's identity (`dev:ino`). Cleanup reads it back before
    it removes anything: a path that is no longer the directory we created is
    somebody else's, and a cleanup that removes it destroys data it never
    owned (review R10).
    """

    path = Path(tempfile.mkdtemp(prefix=f"chatgpt-use-review-{os.getpid()}-"))
    if any(path.iterdir()):
        # `mkdtemp` never returns a directory with contents, so this directory
        # is not the one it made: it was replaced between the call and the
        # check. Refuse it, and leave it alone.
        raise GitError(
            f"the reserved review directory {str(path)!r} is not empty, so it is not the "
            "directory this run reserved. Nothing was removed: the directory was left as it "
            "is."
        )
    status = path.stat()
    try:
        _write_owner_marker(path, f"{status.st_dev}:{status.st_ino}")
    except FileExistsError as exc:
        # Somebody else's marker is already there: the name is contested, so
        # this run cannot claim the directory. Nothing was written through it
        # and nothing was removed.
        raise GitError(
            f"the ownership marker of the reserved review directory {str(path)!r} already "
            "exists, so the name is not this run's. Nothing was written and nothing was removed."
        ) from exc
    except BaseException:
        # The marker could not be written: the directory is ours (`mkdtemp`
        # made it) and no worktree was ever registered for it, so it goes
        # with the failure instead of leaking an empty directory that no
        # pruning can see (review R19). Only an EMPTY directory is removed:
        # anything that appeared in it belongs to somebody else.
        with contextlib.suppress(OSError):
            os.rmdir(path)
        raise
    return path


def _write_owner_marker(worktree: Path, identity: str) -> None:
    """Record the directory's identity in a marker nobody can plant.

    The marker is created EXCLUSIVELY and WITHOUT following a symlink, and
    it is named through the parent's descriptor. A file that is already
    there — or a symlink put where the marker goes — is refused, never
    written through: the marker sits next to the directory in the shared
    temporary directory, and writing it with `Path.write_text()` would
    follow such a symlink into a file that belongs to somebody else
    (review R15).
    """
    marker = _owner_marker(worktree)
    parent_fd = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(
            marker.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(f"{identity}\n")
        except BaseException:
            # The marker is ours — `O_EXCL` created it — so a half-written
            # one goes with the failure: it must not claim the directory
            # (review R19).
            os.unlink(marker.name, dir_fd=parent_fd)
            raise
    finally:
        os.close(parent_fd)


def _owner_marker(worktree: Path) -> Path:
    """The file next to a reserved directory that proves this run owns it."""
    return worktree.with_name(f"{worktree.name}.owner")


def _recorded_identity(worktree: Path) -> str | None:
    """The identity the marker recorded for this run's directory.

    None when the marker is gone or unreadable: a directory nobody claimed
    is not ours, and must not be removed.
    """
    marker = _owner_marker(worktree)
    try:
        # Read through the parent's descriptor and WITHOUT following a
        # symlink: a marker that is a link to somebody else's file is not
        # this run's marker, and reading it would take its content for an
        # identity (review R15).
        parent_fd = os.open(marker.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fd = os.open(marker.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
        with os.fdopen(fd, encoding="utf-8") as handle:
            recorded = handle.read().strip()
    except OSError:
        return None
    return recorded or None


def _is_ours(worktree: Path) -> bool:
    """Whether the path is still the directory this run reserved.

    The marker names the directory's identity, not its path: a path that was
    replaced by another directory (or removed and reused) is not ours, and
    must not be removed by our cleanup.
    """
    recorded = _recorded_identity(worktree)
    if recorded is None:
        return False
    try:
        status = worktree.stat()
    except OSError:
        return False
    return recorded == f"{status.st_dev}:{status.st_ino}"


def _remove_if_ours(worktree: Path) -> None:
    """Remove the reserved directory, but only while it is still ours.

    The marker names the directory's identity, so a path that was replaced
    after the reservation is not ours: removing it would destroy data this run
    never owned (review R10). The identity is checked against the directory
    that is OPENED, not against the path that was stat'ed, so the check and
    the removal cannot be separated (review Extra 1).
    """
    if _remove_owned_tree(worktree):
        with contextlib.suppress(OSError):
            _owner_marker(worktree).unlink()


def _remove_owned_tree(worktree: Path) -> bool:
    """Remove the reserved directory through its PARENT's descriptor.

    The old shape read the marker and then removed the PATH, and a directory
    swapped in between was deleted - data this run never owned (review
    Extra 1). Here the parent directory is opened once, the worktree is
    opened RELATIVE to that descriptor with O_NOFOLLOW, and the identity of
    the OPEN file is compared with the marker. Everything inside is then
    removed through that descriptor, so a swap cannot redirect the removal;
    only the final rmdir names the entry again, and only after the name has
    been checked to still point at the inode that was emptied.

    The residual is stated rather than hidden: the name is checked and then
    removed, so a swap in THAT window can still make the rmdir remove an
    EMPTY directory that is not ours. It removes nothing that had content -
    the old shape could delete a whole tree.

    False means nothing was removed: the directory is not ours, or it is
    gone, or the removal failed.
    """
    recorded = _recorded_identity(worktree)
    if recorded is None:
        return False
    try:
        # The PARENT is opened by path: it is the system's temp directory, and
        # refusing a symlinked temp root would leave every review worktree on
        # disk. The name inside it is resolved through THIS descriptor, which
        # is what a swap has to beat.
        parent_fd = os.open(worktree.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return False
    try:
        try:
            fd = os.open(
                worktree.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
        except OSError:
            return False
        try:
            info = os.fstat(fd)
            if f"{info.st_dev}:{info.st_ino}" != recorded:
                return False
            _empty_directory(fd)
            try:
                now = os.stat(worktree.name, dir_fd=parent_fd, follow_symlinks=False)
            except OSError:
                return False
            if f"{now.st_dev}:{now.st_ino}" != recorded:
                return False
            os.rmdir(worktree.name, dir_fd=parent_fd)
            return True
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)


def _empty_directory(fd: int) -> None:
    """Remove everything inside an open directory, through its descriptor.

    A link is unlinked, never followed: a link inside the worktree may point
    anywhere, and the rule this module keeps is that an outward link is never
    read.
    """
    with os.scandir(fd) as entries:
        for entry in entries:
            name = entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if is_dir:
                try:
                    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError:
                    continue
                try:
                    _empty_directory(child)
                finally:
                    os.close(child)
                with contextlib.suppress(OSError):
                    os.rmdir(name, dir_fd=fd)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=fd)


def _copy_changes(
    git: GitFacade,
    repo: Path,
    worktree: Path,
    repo_tree: filesystem.Tree,
    work_tree: filesystem.Tree,
    *,
    cancelled: threading.Event | None = None,
) -> tuple[str, ...]:
    """Apply the tracked diff, then materialise the untracked files.

    Returns the untracked entries that were NOT carried into the worktree, so
    the review can say its workspace is smaller than the working tree.

    Untracked entries are recreated as what they are: a symlink stays a symlink
    (`os.symlink`), so its target is never dereferenced into the worktree. A
    broken link is recreated broken rather than failing the review.
    """
    excluded: list[str] = []
    diff = git.run("diff", "HEAD", "--binary", cancelled=cancelled)
    _refuse_if_cut(diff, "the tracked diff")
    patch = diff.stdout
    if patch:
        # The patch goes in on stdin, so there is no temp file to leak or cap.
        git.run("apply", "--whitespace=nowarn", "-", stdin=patch, cwd=worktree, cancelled=cancelled)

    listing = git.run("ls-files", "--others", "--exclude-standard", "-z", cancelled=cancelled)
    # A cut listing is the dangerous one: `split("\0")` on a truncated stream
    # yields the files it got to, and the review would then look complete while
    # silently missing untracked work. A cut PATCH is caught by `git apply`
    # refusing it, but both are refused here with the same reason.
    _refuse_if_cut(listing, "the untracked file list")
    untracked = listing.stdout
    budget = _Budget()
    for rel in untracked.split("\0"):
        if not rel:
            continue
        # The budget is charged INSIDE `_materialise`, from the descriptor it
        # copies through: a size read from the path first would describe a
        # different file whenever the entry is swapped (review R20).
        if not _materialise(repo_tree, work_tree, repo, worktree, rel, rel, budget):
            # Skipped on purpose (an outward link, a fifo, a device). Recorded
            # so the review can say its workspace is smaller than the tree.
            excluded.append(rel)
            continue
        # `--intent-to-add` is what makes `git diff` in the worktree show a
        # file that was never committed; `IndexFile.add()` is not the same.
        git.run("add", "--intent-to-add", "--", rel, cwd=worktree, cancelled=cancelled)
    return tuple(excluded)


class _Budget:
    """The total bytes of untracked content the review will copy.

    A dump, an image or a generated file can be gigabytes. The limit is on the
    TOTAL, so ten medium files cannot add up to one enormous one, and it is
    charged from the descriptor that is about to be copied rather than from a
    path stat (review R20).
    """

    def __init__(self) -> None:
        self.total = 0

    def add(self, size: int, source: Path) -> None:
        self.total += size
        if self.total > UNTRACKED_MAX_BYTES:
            raise GitError(
                f"the untracked files are over the {UNTRACKED_MAX_BYTES} byte review "
                f"budget (hit while adding {source.name!r}); commit them, add them to "
                "`.gitignore`, or review a smaller change. Nothing was left behind: "
                "the worktree is removed."
            )


def _refuse_if_cut(output: GitOutput, what: str) -> None:
    """Refuse the review when git's answer is a PREFIX, for any reason.

    The facade bounds every command's output to keep memory finite. For most
    callers that is a note on the result; for THESE it is a correctness
    problem, because the worktree is built out of what the command printed. A
    cut `diff` or `ls-files` builds a worktree that is quietly missing part of
    the user's work, and the review then reports on a change it never saw — the
    one thing it must not do.

    `partial`, not `truncated`: the cap is only one way the text can be a
    prefix. A descendant holding the pipe cuts it just as short, and a worktree
    built from that answer is just as incomplete (reviews R8, R10).
    """
    if output.partial:
        # The reason decides the advice (review R11). The cap means "review a
        # smaller change"; a held pipe means the command's output was cut by
        # something the user did not do, and telling them to commit less would
        # send them the wrong way. Both refuse: a worktree built from a prefix
        # is incomplete either way.
        if output.truncated:
            raise GitError(
                f"{what} is larger than the {GIT_OUTPUT_CAP} byte limit, so the review "
                "worktree would be missing part of your work. Commit some of it, or "
                "review a smaller change. Nothing was left behind: the worktree is "
                "removed."
            )
        raise GitError(
            f"{what} was cut short before it finished: a process git started kept the "
            "output pipe open after it exited, so the worktree would be missing part of "
            "your work. This is not a size limit — re-run the review. Nothing was left "
            "behind: the worktree is removed."
        )


def _materialise(
    repo_tree: filesystem.Tree,
    work_tree: filesystem.Tree,
    repo: Path,
    worktree: Path,
    src: str,
    dst: str,
    budget: _Budget,
) -> bool:
    """Recreate one untracked entry inside the worktree, or skip it.

    `src` names the entry in the REPOSITORY's tree and `dst` names it in the
    WORKTREE's tree. Both trees are HELD descriptors, so every step below is
    relative to a root that cannot be re-pointed.

    A link that points outside the repository is SKIPPED, not copied. Copying
    the link alone would still let the reviewer read through it, and copying
    what it points at would copy the secret outright; the review never needs
    either. A link that stays inside the repository is reproduced as a link.

    BOTH sides are descriptor-verified (reviews R20, P1, R50/R51). The history
    is worth keeping in view: first the source was path-based (three walks, and a
    swap copied a secret); then the source was fixed and the destination was
    still `mkdir(parents=True)` + `dst.open("wb")`; then the destination was
    created through `create_in_tree` and RE-OPENED BY PATH, so a swap of the
    worktree's parent between the two sent the copy outside the tree. Now both
    sides are relative to the PINNED ROOT descriptor, and the destination is
    created and written through ONE open, so there is no window between them.

    RESIDUAL, deliberately not claimed away: a directory RENAMED out of the
    worktree after it was opened still receives writes through the descriptor,
    because a descriptor names an inode and an inode can move. Pinned by a test.
    For this workflow the window is the preparation of a worktree this process
    just created, and it closes when preparation finishes.
    """
    parent = dst.rpartition("/")[0]
    try:
        if parent:
            work_tree.ensure_directory(parent)
    except (OSError, ValueError):
        return False

    try:
        info = os.lstat(src, dir_fd=repo_tree.fd)
    except OSError:
        return False

    if stat.S_ISLNK(info.st_mode):
        target = _link_text(repo, worktree, src, dst, os.readlink(src, dir_fd=repo_tree.fd))
        if target is None:
            return False
        try:
            work_tree.create(dst, symlink_to=target)
        except (OSError, ValueError):
            return False
        return True

    # `O_NOFOLLOW` on the file AND on every parent component. A FIFO,
    # socket or device is refused by the fstat check inside, rather than
    # opened and blocked on.
    try:
        handle = filesystem.open_regular_in_tree(
            repo_tree.fd, src, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        )
    except (OSError, ValueError):
        # Not a regular file (or no longer reachable): not reviewable content.
        return False

    with os.fdopen(handle, "rb") as reader:
        try:
            info = os.fstat(reader.fileno())
            budget.add(info.st_size, repo / src)
            # ONE open creates the destination beneath the pinned root with the
            # kernel checking containment, and writes through it: the earlier
            # create-then-reopen left a window a rename could use (review P1).
            # The MODE comes from the verified source descriptor, so no
            # `copymode` path walk is needed either.
            writer = filesystem.open_in_tree(
                work_tree.fd,
                dst,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                stat.S_IMODE(info.st_mode) or 0o644,
            )
            with os.fdopen(writer, "wb") as out:
                shutil.copyfileobj(reader, out, 1 << 20)
        except (OSError, ValueError):
            return False
    return True


def _link_text(repo: Path, worktree: Path, src: str, dst: str, target: str) -> str | None:
    """The link text to create inside the worktree, or `None` to skip it.

    A BROKEN link is kept: it points at nothing to leak, and a reviewer should
    see the tree as it really is. A link whose target resolves outside the
    repository is skipped — copying it would let the reviewer read the external
    file through it, and copying what it points at would copy the secret
    outright.

    An ABSOLUTE link that stays inside the repository is REDIRECTED. Its text
    names the user's own checkout, so keeping it would leave the worktree
    reading files that are not the ones under review — and the reviewer would
    see a path outside its workspace. The redirected text names the same path
    inside the worktree, so the link keeps its meaning and stays contained.

    The target is checked lexically first, so a link that does not resolve is
    still judged by where its text points.
    """
    repo = repo.resolve()
    candidate = Path(target)
    if not candidate.is_absolute():
        candidate = repo / src.rpartition("/")[0] / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        # Nothing to resolve: broken or a link loop. Judge the written path.
        resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(repo):
        return None
    if not Path(target).is_absolute():
        # A relative link keeps its meaning: the worktree mirrors the tree.
        return target
    return os.path.relpath(worktree / resolved.relative_to(repo), worktree / dst.rpartition("/")[0])


def cleanup_workspace(ws: ReviewWorkspace) -> None:
    """Remove the worktree and its registration. Never raises."""
    repo = getattr(ws, "repo", None)
    if repo is None:
        _remove_if_ours(ws.dir)
        return
    try:
        _cleanup_located(GitFacade.discover(repo), ws.dir)
    except Exception:
        # Discovery itself can fail (the repository went away); the directory
        # we reserved is still ours to remove.
        _remove_if_ours(ws.dir)


def _cleanup_located(git: GitFacade, worktree: Path) -> None:
    """Remove the worktree. Deliberately uncancelled (review R8).

    Every `run` here leaves the flag unset: a cancellation is exactly when this
    has to finish, so passing the caller's event would let the cancel stop the
    removal and leave the directory registered on disk.

    The directory is removed only when it is still the one this run reserved.
    A path that was replaced after the reservation is somebody else's data, and
    removing it would destroy content this run never owned (review R10).
    """
    if not _is_ours(worktree):
        # Not ours: the registration is left for `prune` to sort out, and the
        # directory is left exactly as it is.
        return
    # The removal is OURS, through the held parent descriptor. The git
    # command that removes a worktree deletes the path BY NAME, so a
    # directory swapped in between the ownership check and the removal would
    # be deleted by git as well - the same hole, one process further away.
    # Removing it here and pruning the registration afterwards keeps the
    # decision and the removal on one descriptor.
    _remove_if_ours(worktree)
    with contextlib.suppress(Exception):
        git.run("worktree", "prune", check=False)


class GitWorktree:
    """`application.ports.ReviewWorkspacePort` over a real `git worktree`."""

    def prepare(
        self, cwd: Path, base: str, *, cancelled: threading.Event | None = None
    ) -> ReviewWorkspace:
        return prepare_workspace(cwd, base, cancelled=cancelled)

    def cleanup(self, workspace: ReviewWorkspace) -> None:
        cleanup_workspace(workspace)
