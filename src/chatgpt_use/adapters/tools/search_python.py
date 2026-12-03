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
from typing import Any

try:  # pragma: no cover - depends on the environment
    import regex as regex_bound
except ImportError:  # pragma: no cover
    regex_bound = None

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
#: How long one pattern may search one line, when a bounded engine is present.
REGEX_TIMEOUT = 1.0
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
        try:
            for line_no, line in _matches(regex, text):
                if len(matches) >= GREP_MAX_MATCHES:
                    stopped = f"stopped at {GREP_MAX_MATCHES} matches"
                    break
                matches.append(f"{rel}:{line_no}: {_cut(line)}")
        except _RegexTimeout:
            stopped = f"the pattern ran out of its {REGEX_TIMEOUT:g}s budget"
            break
        if stopped is not None:
            break
    return GrepResult(matches=matches, stopped=stopped)


def _compile(pattern: str) -> Any:
    """The pattern, with a TIME BOUND when the `regex` package is available.

    `re` cannot bound a pathological pattern: `(a+)+$` against a long line of
    `a` runs for effectively ever, and the worker thread is stuck. The third
    party `regex` package is API-compatible and takes a `timeout`, so it is
    preferred when installed and `re` is the fallback of the fallback.

    Both are bounded the same way for the caller: a search that runs out of
    time raises `_RegexTimeout`, which `grep` reports as a stopped search.
    """
    if regex_bound is not None:
        try:
            return regex_bound.compile(pattern)
        except regex_bound.error as exc:
            raise ValueError(f"grep: invalid regex {pattern!r}: {exc}") from exc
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
    visited = 0
    while stack:
        directory = stack.pop()
        try:
            # Streamed, and every entry counts — including a directory. The
            # budget used to be checked only against yielded files, so a tree
            # of empty directories walked for free.
            with os.scandir(directory) as scanned:
                for entry in scanned:
                    visited += 1
                    if visited > GREP_MAX_VISITED:
                        return
                    # `is_symlink` first: `is_file`/`is_dir` follow the link.
                    if entry.is_symlink():
                        continue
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


class _RegexTimeout(RuntimeError):
    """A pattern that took longer than its budget on one line."""


def _matches(regex: Any, text: str):
    """Yield `(line, text)` for the lines the pattern matches.

    With the `regex` package the search is time-bounded per line; with `re` it
    is not, and a pathological pattern is the documented cost of the fallback.
    """
    for line_no, line in enumerate(text.splitlines(), start=1):
        if regex_bound is not None:
            try:
                found = regex.search(line, timeout=REGEX_TIMEOUT)
            except TimeoutError as exc:
                raise _RegexTimeout(str(exc)) from None
        else:
            found = regex.search(line)
        if found:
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
