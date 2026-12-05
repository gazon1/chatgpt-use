"""The findings of the thirteenth review round.

Offline, and about the worktree defects the round named:

- the copy was CREATED through the pinned root descriptor and then RE-OPENED
  by absolute path, so a rename of the worktree directory between the two sent
  the copy outside the tree the descriptor had pinned;
- an absolute link that stayed inside the repository kept its text, so the
  worktree read the user's own checkout instead of the copy under review.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from chatgpt_use.application.agent_loop import (
    REVIEW_EVIDENCE,
    RUN_EVIDENCE,
    AgentPorts,
    Evidence,
    run_agent_loop,
)
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.packets import ToolOutcome, ToolResult


def test_the_copy_is_written_through_the_pinned_root_not_the_path(tmp_path: Path) -> None:
    """The write must not go through the path after the create.

    The destination was created relative to the pinned root descriptor and then
    re-opened by absolute path. A RENAME of the worktree directory -- not a
    symlink, so nothing refuses it -- puts a different directory at that name,
    and the re-open wrote the copy there.
    """
    from chatgpt_use.adapters.tools import filesystem, worktree

    repo = tmp_path / "repo"
    repo.mkdir()
    src = repo / "a.txt"
    src.write_text("payload\n", encoding="utf-8")
    work = tmp_path / "worktree"
    work.mkdir()
    real_open = filesystem.open_in_tree
    swapped: list[bool] = []

    def open_then_swap(root_fd: int, relative: str, flags: int, mode: int = 0o644) -> int:
        handle = real_open(root_fd, relative, flags, mode)
        if swapped:
            return handle
        swapped.append(True)
        # The swap lands exactly in the window between create and write.
        work.rename(tmp_path / "worktree-moved")
        work.mkdir()
        (work / "out").mkdir()
        return handle

    filesystem.open_in_tree = open_then_swap  # type: ignore[assignment]
    try:
        with filesystem.Tree.open(repo) as repo_tree, filesystem.Tree.open(work) as work_tree:
            copied = worktree._materialise(
                repo_tree, work_tree, repo, work, "a.txt", "out/a.txt", worktree._Budget()
            )
    finally:
        filesystem.open_in_tree = real_open  # type: ignore[assignment]

    assert swapped, "the test never performed the swap"
    assert copied is True, "the entry was skipped instead of copied"
    assert not (work / "out" / "a.txt").exists(), "the copy was written through the swapped path"
    assert (tmp_path / "worktree-moved" / "out" / "a.txt").read_text(
        encoding="utf-8"
    ) == "payload\n"


def test_an_absolute_link_inside_the_repository_is_redirected(tmp_path: Path) -> None:
    """An absolute link kept its text, so the worktree read the ORIGINAL checkout."""
    from chatgpt_use.adapters.tools import filesystem, worktree

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "real.txt").write_text("payload\n", encoding="utf-8")
    src = repo / "link.txt"
    src.symlink_to(repo / "real.txt")
    work = tmp_path / "worktree"
    work.mkdir()
    (work / "real.txt").write_text("payload\n", encoding="utf-8")

    with filesystem.Tree.open(repo) as repo_tree, filesystem.Tree.open(work) as work_tree:
        copied = worktree._materialise(
            repo_tree, work_tree, repo, work, "link.txt", "link.txt", worktree._Budget()
        )

    assert copied is True
    link = work / "link.txt"
    assert not os.path.isabs(os.readlink(link)), "the link still points at the original checkout"
    assert link.resolve().is_relative_to(work.resolve())
    assert link.read_text(encoding="utf-8") == "payload\n"


def test_a_relative_link_inside_the_repository_stays_relative(tmp_path: Path) -> None:
    """A relative link already means the same path in the worktree."""
    from chatgpt_use.adapters.tools import filesystem, worktree

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "real.txt").write_text("payload\n", encoding="utf-8")
    src = repo / "link.txt"
    src.symlink_to("real.txt")
    work = tmp_path / "worktree"
    work.mkdir()
    (work / "real.txt").write_text("payload\n", encoding="utf-8")

    with filesystem.Tree.open(repo) as repo_tree, filesystem.Tree.open(work) as work_tree:
        copied = worktree._materialise(
            repo_tree, work_tree, repo, work, "link.txt", "link.txt", worktree._Budget()
        )

    assert copied is True
    assert os.readlink(work / "link.txt") == "real.txt"


def test_a_link_outside_the_repository_is_not_materialised(tmp_path: Path) -> None:
    """A link that leaves the repository is skipped, not copied."""
    from chatgpt_use.adapters.tools import filesystem, worktree

    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP-SECRET\n", encoding="utf-8")
    src = repo / "link.txt"
    src.symlink_to(outside)
    work = tmp_path / "worktree"
    work.mkdir()

    with filesystem.Tree.open(repo) as repo_tree, filesystem.Tree.open(work) as work_tree:
        copied = worktree._materialise(
            repo_tree, work_tree, repo, work, "link.txt", "link.txt", worktree._Budget()
        )

    assert copied is False
    assert not (work / "link.txt").exists()


# -- the agent loop: an answer is only completed when the work is behind it ---


def _calls(*calls: tuple[str, str, dict[str, object]]) -> str:
    """A fenced tool-call block, the way the model writes it."""
    body = {"tool_calls": [{"id": i, "name": n, "input": a} for i, n, a in calls]}
    return "```json\n" + json.dumps(body) + "\n```"


class _Channel:
    """A channel that answers each send from a script."""

    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.sent: list[str] = []

    async def __call__(self, message: str) -> str:
        self.sent.append(message)
        return self.replies[min(len(self.sent), len(self.replies)) - 1]


class _Executor:
    """Answers every call with a result whose `ok` is the given flag."""

    def __init__(self, ok: bool = True) -> None:
        self.ok = ok
        self.seen: list[str] = []

    async def execute(self, name: str, arguments: dict[str, object], call_id: str) -> ToolResult:
        self.seen.append(name)
        return ToolOutcome(
            id=call_id,
            ok=self.ok,
            content=f"output of {name}",
            operation=_OPERATIONS.get(name, ""),
            paths=(str(arguments.get("path", "")),) if name in ("read_file", "grep") else (),
        )


#: What each tool DID, as the executor reports it.
_OPERATIONS = {"read_file": "read", "grep": "grep", "git_diff": "diff"}

SPECS = [
    {"name": "read_file", "description": "read", "input_schema": {"type": "object"}},
    {"name": "git_diff", "description": "diff", "input_schema": {"type": "object"}},
    {"name": "grep", "description": "grep", "input_schema": {"type": "object"}},
]


def _ports(channel: _Channel, executor: _Executor, evidence: Evidence) -> AgentPorts:
    return AgentPorts(
        send=channel,
        execute=executor.execute,
        max_steps=4,
        say=lambda _line: None,
        evidence=evidence,
    )


def test_a_reply_with_no_tool_call_is_not_completed() -> None:
    """The model wrote the answer itself; nothing was inspected or run."""
    channel = _Channel(["prose", "still prose"])
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, _Executor(), RUN_EVIDENCE)))
    assert outcome.status is RequestStatus.incomplete
    assert outcome.text == "still prose"
    assert outcome.error is not None and "no tool call succeeded" in outcome.error.message


def test_a_run_whose_calls_all_failed_is_not_completed() -> None:
    """A refused or broken call is not work; the answer rests on nothing."""
    channel = _Channel([_calls(("c1", "read_file", {"path": "a"})), "the answer"])
    executor = _Executor(ok=False)
    outcome = asyncio.run(run_agent_loop("task", SPECS, _ports(channel, executor, RUN_EVIDENCE)))
    assert executor.seen == ["read_file"]
    assert outcome.status is RequestStatus.incomplete


def test_a_review_without_the_diff_is_not_completed() -> None:
    """A review that never fetched the diff reviewed nothing."""
    channel = _Channel([_calls(("c1", "read_file", {"path": "a"})), "the findings"])
    outcome = asyncio.run(
        run_agent_loop("task", SPECS, _ports(channel, _Executor(), REVIEW_EVIDENCE))
    )
    assert outcome.status is RequestStatus.incomplete
    assert outcome.error is not None and "git_diff" in outcome.error.message


def test_a_review_with_the_diff_but_no_source_inspection_is_not_completed() -> None:
    """The diff alone is not a review: the code behind it was never read."""
    channel = _Channel([_calls(("c1", "git_diff", {})), "the findings"])
    outcome = asyncio.run(
        run_agent_loop("task", SPECS, _ports(channel, _Executor(), REVIEW_EVIDENCE))
    )
    assert outcome.status is RequestStatus.incomplete
    assert outcome.error is not None and "read_file" in outcome.error.message


def test_a_review_with_the_diff_and_a_source_file_is_completed() -> None:
    """The evidence is there, so the answer may be completed."""
    channel = _Channel(
        [_calls(("c1", "git_diff", {})), _calls(("c2", "read_file", {"path": "a"})), "the findings"]
    )
    outcome = asyncio.run(
        run_agent_loop("task", SPECS, _ports(channel, _Executor(), REVIEW_EVIDENCE))
    )
    assert outcome.status is RequestStatus.completed
    assert outcome.text == "the findings"
