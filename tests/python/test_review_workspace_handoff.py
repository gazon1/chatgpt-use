"""The review workspace: the exits nobody watches.

Three defects this file pins down:

- A cancellation during the PREPARATION used to leave the worktree the
  abandoned thread still built behind on disk (review P2.1): the wait was
  dropped, the thread kept preparing, and nobody held the name of the
  worktree it created.
- The diagnostics the workflow prints sat OUTSIDE the try/finally, so a
  failure in one of them skipped the cleanup (review P2.2).
- The removal checked the ownership marker and then removed the PATH, and a
  directory swapped in between was deleted (review Extra 1).
"""

from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import worktree
from chatgpt_use.application import workflows
from chatgpt_use.application.requests import ReviewRequest
from chatgpt_use.domain.errors import RequestStatus


@dataclass
class _Port:
    """A workspace port whose preparation can be held open.

    The real one copies a working tree, which takes long enough for a
    cancellation to land in the middle of it. This one waits for the test.
    """

    ws: Any
    started: threading.Event = field(default_factory=threading.Event)
    release: threading.Event = field(default_factory=threading.Event)
    cleaned: list[Any] = field(default_factory=list)

    def prepare(self, cwd: Path, base: str, *, cancelled: threading.Event | None = None) -> Any:
        self.started.set()
        self.release.wait(timeout=30)
        return self.ws

    def cleanup(self, workspace: Any) -> None:
        self.cleaned.append(workspace)


def _never_reached(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("the review never reached the agent loop")


def _review(port: _Port, say: Any) -> Any:
    return workflows.run_review(
        ReviewRequest(base="main"),
        channel_factory=_never_reached,
        tool_executor=_never_reached,
        specs_for_profile=_never_reached,
        workspace=port,
        say=say,
    )


def test_a_cancelled_review_removes_the_worktree_the_abandoned_thread_built(
    tmp_path: Path,
) -> None:
    """The wait is dropped on cancellation; the worktree is not (review P2.1)."""
    ws = worktree.ReviewWorkspace(dir=tmp_path / "wt", merge_base="abc1234", changed_files=1)
    port = _Port(ws=ws)

    async def drive() -> None:
        task = asyncio.create_task(_review(port, lambda _line: None))
        while not port.started.is_set():
            await asyncio.sleep(0.01)
        task.cancel()
        # Let the cancellation reach the workflow: it is waiting for the
        # thread, and the thread is waiting for the test.
        await asyncio.sleep(0.1)
        port.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    assert port.cleaned == [ws], "the worktree the abandoned thread built is removed"


def test_the_worktree_is_removed_when_a_diagnostic_raises(tmp_path: Path) -> None:
    """The diagnostics are inside the try, so the cleanup runs (review P2.2)."""
    ws = worktree.ReviewWorkspace(dir=tmp_path / "wt", merge_base="abc1234", changed_files=1)
    port = _Port(ws=ws)
    port.release.set()

    def say(_line: str) -> None:
        raise RuntimeError("the terminal is gone")

    outcome = asyncio.run(_review(port, say))
    assert outcome.status is RequestStatus.failed
    assert port.cleaned == [ws], "a failing diagnostic still removes the worktree"


def test_the_reserved_directory_is_removed_through_its_parent(tmp_path: Path) -> None:
    """The ordinary path still removes the worktree this run reserved."""
    target = tmp_path / "wt"
    (target / "nested").mkdir(parents=True)
    (target / "nested" / "file.txt").write_text("x", encoding="utf-8")
    (target / "link").symlink_to("/etc")
    status = target.stat()
    worktree._owner_marker(target).write_text(
        f"{status.st_dev}:{status.st_ino}\n", encoding="utf-8"
    )

    assert worktree._remove_owned_tree(target) is True
    assert not target.exists()


def test_a_directory_swapped_in_during_the_removal_is_not_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check and the removal cannot be separated (review Extra 1)."""
    target = tmp_path / "wt"
    target.mkdir()
    status = target.stat()
    worktree._owner_marker(target).write_text(
        f"{status.st_dev}:{status.st_ino}\n", encoding="utf-8"
    )

    original = worktree._empty_directory

    def _swap(fd: int) -> None:
        # The path is replaced WHILE the removal is under way.
        os.rename(target, tmp_path / "moved")
        target.mkdir()
        (target / "keep.txt").write_text("mine", encoding="utf-8")
        original(fd)

    monkeypatch.setattr(worktree, "_empty_directory", _swap)
    removed = worktree._remove_owned_tree(target)

    assert removed is False
    assert (target / "keep.txt").read_text(encoding="utf-8") == "mine", (
        "the directory that took the name was deleted"
    )


def test_the_ownership_marker_is_never_written_through_a_symlink(tmp_path: Path) -> None:
    """A symlink planted where the marker goes is refused, not followed.

    The marker sits next to the review directory in the shared temporary
    directory, so another local user can put a link there. Writing it
    through that link would truncate a file that belongs to somebody else
    (review R15).
    """
    victim = tmp_path / "victim.txt"
    victim.write_text("the original\n", encoding="utf-8")
    worktree._owner_marker(tmp_path / "review").symlink_to(victim)

    with pytest.raises(FileExistsError):
        worktree._write_owner_marker(tmp_path / "review", "1:2")

    assert victim.read_text(encoding="utf-8") == "the original\n"


def test_a_symlinked_marker_is_not_an_identity(tmp_path: Path) -> None:
    """A link to somebody else's file is not this run's ownership marker."""
    victim = tmp_path / "victim.txt"
    victim.write_text("1:2\n", encoding="utf-8")
    worktree._owner_marker(tmp_path / "review").symlink_to(victim)

    assert worktree._recorded_identity(tmp_path / "review") is None
