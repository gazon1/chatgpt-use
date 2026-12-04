"""The line numbering of the streaming reader, and the budget on its scan.

`readline(size)` may return PART of a line, so a fragment is not a line. A
reader that counted fragments called the continuation of line 1 "line 2", and
an offset past the end of the file was reported from a line count that was
never right. The reader also skipped the rest of an oversized line without
limit, which is how a file with one huge line turned into gigabytes of
pointless reading.

Nothing here touches the network or a browser.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from chatgpt_use.adapters.tools import filesystem

#: A file big enough that a reader which took it all would be obvious.
GIANT = 2 * 1024 * 1024


def _counting_reader(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Make the bytes the reader pulls from the file observable.

    The descriptor the reader opens is duplicated, so the copy shares the
    file position: after the call, `lseek` on it says how far the reader
    actually got.
    """
    duplicates: list[int] = []
    real_open = filesystem.open_regular_in_tree

    def _open(root_fd: int, relative: str, flags: int) -> int:
        handle = real_open(root_fd, relative, flags)
        duplicates.append(os.dup(handle))
        return handle

    monkeypatch.setattr(filesystem, "open_regular_in_tree", _open)
    return duplicates


def _position(duplicates: list[int]) -> int:
    return os.lseek(duplicates[0], 0, os.SEEK_CUR)


def test_a_line_longer_than_one_read_is_still_one_line(tmp_path: Path) -> None:
    """The second line of a file whose first line does not fit in one read."""
    path = tmp_path / "long.txt"
    path.write_bytes(b"x" * 200_000 + b"\n" + b"second\n")

    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("long.txt", offset=2, limit=10, max_chars=1_000)

    assert window.startswith("second\n"), "offset 2 is the SECOND line, not its tail"
    assert "x" not in window
    assert "lines 2-2" in window


def test_an_offset_past_the_end_is_still_refused(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"one\ntwo\n")

    with filesystem.Tree.open(tmp_path) as tree, pytest.raises(ValueError, match="past the end"):
        tree.read_window("a.txt", offset=9, limit=10, max_chars=1_000)


def test_a_huge_line_is_cut_without_reading_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window is cut, and the rest of the huge line is never read."""
    path = tmp_path / "giant.txt"
    path.write_bytes(b"y" * GIANT + b"\nsecond\n")
    duplicates = _counting_reader(monkeypatch)

    started = time.monotonic()
    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("giant.txt", offset=1, limit=10, max_chars=1_000)
    elapsed = time.monotonic() - started

    assert window.startswith("y" * 1_000)
    assert "[line truncated]" in window
    assert "lines 1-1" in window
    assert elapsed < 5.0, "a huge line must not cost the whole file"
    assert _position(duplicates) < GIANT // 4, "the reader stopped at the window"


def test_the_scan_budget_stops_a_skip_that_would_read_a_whole_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reaching line 2 means skipping line 1, and line 1 does not fit."""
    path = tmp_path / "giant.txt"
    path.write_bytes(b"y" * GIANT + b"\nsecond\n")
    duplicates = _counting_reader(monkeypatch)

    started = time.monotonic()
    with filesystem.Tree.open(tmp_path) as tree:
        result = tree.read_window("giant.txt", offset=2, limit=10, max_chars=1_000)
    elapsed = time.monotonic() - started

    assert "the scan budget ran out before line 2 was reached" in result
    assert elapsed < 5.0
    assert _position(duplicates) < GIANT, "the skip stopped at the budget"
