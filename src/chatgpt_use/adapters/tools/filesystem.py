"""The filesystem tools: read, write, edit and list.

Two budgets the review of PR #52 found missing:

- `read_file` read the WHOLE file and then sliced a window out of it, so the
  memory cost was the file's size, not the window's. Here the file is streamed
  and the reader stops at the end of the window.
- `list_dir` sorted the entire tree before applying its entry limit. Here the
  walk stops when the budget is reached; the order is the walk's own, which is
  what a listing an agent reads actually needs.

Path confinement is `resolve_path`'s job (it refuses `..`, absolute escapes and
symlinks that leave the workspace). These helpers assume they were given a path
that already passed it, and they add the one check `resolve_path` cannot make
for them: they never follow a link after the fact.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = [
    "LIST_MAX_ENTRIES",
    "LIST_MAX_VISITED",
    "READ_MAX_CHARS",
    "READ_MAX_LINES",
    "READ_WINDOW_LINES",
    "read_window_streaming",
    "walk_entries",
]

#: Lines `read_file` returns when the caller names no `limit`.
READ_WINDOW_LINES = 600
#: Most lines one `read_file` call may ask for.
READ_MAX_LINES = 2_000
#: Most characters one `read_file` call returns.
READ_MAX_CHARS = 30_000
#: How many entries `list_dir` will name.
LIST_MAX_ENTRIES = 5_000
#: How many filesystem entries `list_dir` will visit before it gives up.
LIST_MAX_VISITED = 20_000


def read_window_streaming(
    path: Path, *, offset: int, limit: int, max_chars: int = READ_MAX_CHARS
) -> str:
    """The window of `path` from 1-based `offset`, reading only what it needs.

    The file is read line by line and the loop stops at the end of the window,
    so a huge file costs the window and not the file. Memory is the window, not
    the file.
    """
    if offset < 1:
        offset = 1
    out: list[str] = []
    chars = 0
    last = offset - 1
    total_unknown = False
    shown_lines = 0
    with path.open("rb") as handle:
        for line_no, raw in enumerate(handle, start=1):
            if line_no < offset:
                continue
            if shown_lines >= limit:
                total_unknown = True
                break
            line = raw.decode("utf-8", errors="replace")
            if chars + len(line) > max_chars and shown_lines > 0:
                total_unknown = True
                break
            out.append(line)
            chars += len(line)
            shown_lines += 1
            last = line_no
        # Only when the window ended on the file's last line is the total known
        # without a second pass; otherwise the footer says "at least".
        if not total_unknown:
            remaining = handle.readline()
            total_unknown = bool(remaining)

    if offset > last and not out:
        raise ValueError(f"read_file: offset {offset} is past the end of the file")

    body = "".join(out)
    if offset == 1 and not total_unknown:
        return body
    if body and not body.endswith("\n"):
        body += "\n"
    # A streamed window cannot know the file's total line count without
    # reading to the end, which is what this reader exists to avoid. It says
    # what it showed and where to continue, and says "more" rather than
    # inventing a total.
    footer = f"[read_file: lines {offset}-{last}"
    footer += " (more below)" if total_unknown else ""
    if total_unknown:
        footer += f"; read on with offset={last + 1}"
    footer += "]"
    return body + footer


def walk_entries(root: Path, *, max_entries: int = LIST_MAX_ENTRIES) -> tuple[list[str], bool]:
    """The entries under `root`, relative to it, up to a budget.

    Returns the names and whether the budget cut the walk. Symlinks are never
    followed: a listing must not be a way to enumerate outside the workspace,
    and a link loop must not hang the walk.
    """
    lines: list[str] = []
    visited = 0
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited > LIST_MAX_VISITED or len(lines) >= max_entries:
                return lines, True
            if entry.is_symlink():
                # Named, but not entered: the caller sees it exists and is not
                # asked to follow it.
                lines.append(_relative(Path(entry.path), root) + "@")
                continue
            try:
                if entry.is_dir():
                    lines.append(_relative(Path(entry.path), root) + "/")
                    stack.append(Path(entry.path))
                else:
                    lines.append(_relative(Path(entry.path), root))
            except OSError:
                continue
    lines.sort()
    return lines, False


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()
