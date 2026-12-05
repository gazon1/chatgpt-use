"""The descriptor-relative filesystem API.

The workspace is opened ONCE and every operation names its target relative to
that descriptor. These tests pin the two things that make it worth having: the
operations really are relative to one held descriptor, and a component swapped
for a symlink after the resolution is refused rather than followed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from chatgpt_use.adapters.tools import filesystem
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.adapters.tools.traversal import TraversalState
from chatgpt_use.domain.enums import PermissionMode


def test_every_operation_is_relative_to_the_held_descriptor(tmp_path: Path) -> None:
    """One root, opened once; every operation names its target under it."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("one\n", encoding="utf-8")

    with filesystem.Tree.open(tmp_path) as tree:
        tree.ensure_directory("sub")
        tree.write("sub/b.txt", b"two\n")
        assert tree.read_window("sub/b.txt", offset=1, limit=10) == "two\n"
        text, identity = tree.read_verified("sub/a.txt", limit=1024, tool="test")
        assert text == "one\n"
        assert identity[0] > 0

        entries, traversal = tree.list()
        assert "sub/a.txt" in entries
        assert traversal.state is TraversalState.complete


def test_a_component_swapped_for_a_link_after_the_resolution_is_refused(
    tmp_path: Path,
) -> None:
    """The name was resolved before the swap; the DESCRIPTOR refuses it."""
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    (workspace / "sub").mkdir(parents=True)

    with filesystem.Tree.open(workspace) as tree:
        relative = tree.resolve("sub/a.txt")
        # The swap lands exactly in the window the resolution left open.
        shutil.rmtree(workspace / "sub")
        (workspace / "sub").symlink_to(outside, target_is_directory=True)

        with pytest.raises(OSError):
            tree.write(relative, b"payload\n")

    assert not (outside / "a.txt").exists(), "the write went through the swapped component"


def test_the_tools_refuse_a_name_that_leaves_the_workspace(tmp_path: Path) -> None:
    """A link that leads out is refused at the resolution, before any write."""
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    (workspace / "sub").mkdir(parents=True)
    executor = ToolExecutor(cwd=workspace, permission_mode=PermissionMode.safe, auto_approve=True)

    assert executor.execute("write_file", {"path": "sub/a.txt", "content": "x"}).ok
    shutil.rmtree(workspace / "sub")
    (workspace / "sub").symlink_to(outside, target_is_directory=True)

    result = executor.execute("write_file", {"path": "sub/b.txt", "content": "x"})
    assert result.ok is False
    assert "escapes the workspace" in result.content
    assert not (outside / "b.txt").exists()
