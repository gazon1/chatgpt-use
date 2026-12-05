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

#: A character that takes FOUR bytes in UTF-8, so a line of `BUDGET` of them
#: is four times the budget in bytes: the read's ceiling lands exactly on
#: the end of the line, and the line's own newline sits AT that ceiling.
FOUR_BYTE = chr(0x1D11E)
#: The budget those lines are read with.
BUDGET = 30_000


def _four_byte_line() -> bytes:
    """A line of exactly `BUDGET` four-byte characters, without a newline."""
    return (FOUR_BYTE * BUDGET).encode("utf-8")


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


# -- a line that ends AT the read's ceiling ---------------------------------
#
# `readline(size)` stops at its ceiling, and the ceiling can land exactly on
# the end of a line: the byte after it is the line's OWN newline. `peek` says
# whether ANY byte is there, not whether that byte ends the line, so that
# newline was taken for a continuation: the line was reported as oversized, the
# newline became a line of its own, and the position of the next line was lost.


def test_a_line_that_ends_at_the_budget_is_one_whole_line(tmp_path: Path) -> None:
    """The newline AT the budget ends the line; it is not a line of its own."""
    path = tmp_path / "exact.txt"
    path.write_bytes(_four_byte_line() + b"\n")

    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("exact.txt", offset=1, limit=10, max_chars=BUDGET)

    assert window.count("\n") == 1, "one line, and the newline is not a second one"
    assert "[line truncated]" not in window, "the line ended AT the budget"
    assert "[read_file:" not in window, "the file is ONE line: nothing is below it"


def test_a_line_that_ends_at_the_budget_may_end_with_crlf(tmp_path: Path) -> None:
    """A CRLF terminator at the budget ends the line the same way."""
    path = tmp_path / "crlf.txt"
    path.write_bytes(_four_byte_line() + b"\r\n")

    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("crlf.txt", offset=1, limit=10, max_chars=BUDGET)

    assert window.count("\n") == 1, "one line, and the newline is not a second one"
    assert window.endswith("\r\n"), "the CRLF the file ends the line with is kept"
    assert "[line truncated]" not in window, "the line ended AT the budget"
    assert "[read_file:" not in window, "the file is ONE line: nothing is below it"


def test_the_line_after_the_boundary_line_is_the_next_line(tmp_path: Path) -> None:
    """The next read starts at the next line, not inside the first one."""
    path = tmp_path / "next.txt"
    path.write_bytes(_four_byte_line() + b"\nsecond\n")

    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("next.txt", offset=1, limit=10, max_chars=BUDGET)
        rest = tree.read_window("next.txt", offset=2, limit=10, max_chars=BUDGET)

    assert "[line truncated]" not in window
    assert "lines 1-1" in window
    assert "read on with offset=2" in window
    assert rest.startswith("second\n"), "offset 2 is the second line"
    assert "lines 2-2" in rest
    assert FOUR_BYTE not in rest, "the first line was read again"


def test_a_file_without_a_trailing_newline_ends_its_last_line(tmp_path: Path) -> None:
    """The last line ends at the end of the file, and it is not cut."""
    path = tmp_path / "nonewline.txt"
    path.write_bytes(_four_byte_line())

    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("nonewline.txt", offset=1, limit=10, max_chars=BUDGET)

    assert window.count("\n") == 1, "the reader adds the newline the file lacks"
    assert "[line truncated]" not in window, "the line ended AT the budget"
    assert "[read_file:" not in window, "the file is ONE line: nothing is below it"


def test_the_offset_past_the_boundary_line_names_the_line_after_it(tmp_path: Path) -> None:
    """The offset handed back is the next line, and one past it is refused."""
    path = tmp_path / "two.txt"
    path.write_bytes(_four_byte_line() + b"\nsecond\n")

    with filesystem.Tree.open(tmp_path) as tree:
        at_boundary = tree.read_window("two.txt", offset=2, limit=10, max_chars=BUDGET)
        with pytest.raises(ValueError, match="past the end"):
            tree.read_window("two.txt", offset=3, limit=10, max_chars=BUDGET)

    assert at_boundary.startswith("second\n"), "offset 2 is the line after the boundary"
    assert "lines 2-2" in at_boundary


def test_a_budget_the_line_does_not_fit_cuts_it(tmp_path: Path) -> None:
    """A line that does not fit is cut, and the cut is reported as one."""
    path = tmp_path / "small.txt"
    path.write_bytes(_four_byte_line() + b"\nsecond\n")

    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("small.txt", offset=1, limit=10, max_chars=1_000)

    assert window.startswith(FOUR_BYTE * 1_000)
    assert "[line truncated]" in window
    assert "lines 1-1" in window
    assert "read on with offset=2" in window


def test_a_line_that_goes_on_past_the_ceiling_is_cut_and_is_not_two_lines(
    tmp_path: Path,
) -> None:
    """A REAL continuation is a cut line, and its tail is not a line of its own."""
    path = tmp_path / "long.txt"
    path.write_bytes(b"y" * 200_000 + b"\nsecond\n")

    with filesystem.Tree.open(tmp_path) as tree:
        window = tree.read_window("long.txt", offset=1, limit=10, max_chars=BUDGET)
        rest = tree.read_window("long.txt", offset=2, limit=10, max_chars=BUDGET)

    assert "[line truncated]" in window
    assert "lines 1-1" in window
    assert rest.startswith("second\n"), "the tail of line 1 is not a second line"
