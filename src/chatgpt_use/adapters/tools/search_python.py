"""The `grep` fallback: a bounded walk, for a machine without ripgrep.

`search.py` runs ripgrep, which is the default. This module is what runs when
`rg` is not installed: it is correct and bounded, and slower, and its regex has
no time limit — which is exactly why it is the fallback and not the default.

Three properties, each a bug the review of PR #52 found:

- **No symlinks, ever.** `Path.rglob()` and `is_file()` follow them, so a
  `credentials -> ~/.ssh/id_ed25519` inside the workspace was searched and its
  contents returned. The walk here is `os.scandir`-based and checks
  `is_symlink()` on every entry before it is considered at all.
- **The walk itself is budgeted, not just the output.** Collecting the whole
  tree and then slicing it (`sorted(...)[:N]`) still visits and sorts every
  entry. Here the traversal stops as soon as any budget is reached.
- **Every dimension is capped.** Files visited, files opened, bytes read,
  match count, and the size of one matched line — because a single match of a
  multi-megabyte line is as expensive as many small ones.

The result says `PARTIAL` when a budget stopped it, so the model knows the
answer is not the whole answer.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .search_base import GREP_MAX_LINE_CHARS, GREP_MAX_MATCHES, GrepResult

__all__ = [
    "GREP_MAX_FILES",
    "GREP_MAX_FILE_BYTES",
    "GREP_MAX_LINE_CHARS",
    "GREP_MAX_MATCHES",
    "GREP_MAX_VISITED",
    "GrepResult",
    "grep",
]

#: How many filesystem entries the walk may visit.
GREP_MAX_VISITED = 20_000
#: How many files it may open.
GREP_MAX_FILES = 2_000
#: How many bytes of one file it reads.
GREP_MAX_FILE_BYTES = 4_000_000


def grep(pattern: str, search: Path, workspace: Path) -> GrepResult:
    """Search `search` for `pattern`, confined to `workspace`, within budget."""
    regex = _compile(pattern)
    matches: list[str] = []
    visited = 0
    opened = 0
    stopped: str | None = None

    for path in _files_under(search):
        visited += 1
        if visited > GREP_MAX_VISITED:
            stopped = f"stopped at {GREP_MAX_VISITED} entries visited"
            break
        opened += 1
        if opened > GREP_MAX_FILES:
            stopped = f"stopped at {GREP_MAX_FILES} files read"
            break
        text = _read_text(path)
        if text is None:
            continue
        rel = _relative(path, workspace)
        for line_no, line in _matches(regex, text):
            if len(matches) >= GREP_MAX_MATCHES:
                stopped = f"stopped at {GREP_MAX_MATCHES} matches"
                break
            matches.append(f"{rel}:{line_no}: {_cut(line)}")
        if stopped is not None:
            break
    return GrepResult(matches=matches, stopped=stopped)


def _compile(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"grep: invalid regex {pattern!r}: {exc}") from exc


def _files_under(search: Path):
    """Yield regular files under `search`, never following a symlink.

    A single file is yielded as itself. A directory is walked with `scandir`,
    which gives the entry type without a second stat, and a symlink — to a
    file or a directory — is skipped outright.
    """
    if search.is_symlink():
        return
    if search.is_file():
        yield search
        return
    stack = [search]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            # `is_symlink` first: `is_file`/`is_dir` would follow the link.
            if entry.is_symlink():
                continue
            try:
                if entry.is_dir():
                    stack.append(Path(entry.path))
                elif entry.is_file():
                    yield Path(entry.path)
            except OSError:
                continue


def _read_text(path: Path) -> str | None:
    """The first budget of the file as text, or `None` when it is not text.

    The read is bounded, so a multi-gigabyte file costs the budget and no more.
    """
    try:
        with path.open("rb") as handle:
            data = handle.read(GREP_MAX_FILE_BYTES)
    except OSError:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _matches(regex: re.Pattern[str], text: str):
    for line_no, line in enumerate(text.splitlines(), start=1):
        if regex.search(line):
            yield line_no, line


def _relative(path: Path, workspace: Path) -> str:
    try:
        return path.relative_to(workspace).as_posix()
    except ValueError:
        return path.as_posix()


def _cut(line: str) -> str:
    if len(line) <= GREP_MAX_LINE_CHARS:
        return line
    return line[:GREP_MAX_LINE_CHARS] + "…[line truncated]"
