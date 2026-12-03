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
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:  # pragma: no cover - depends on the environment
    import regex as regex_bound
except ImportError:  # pragma: no cover
    regex_bound = None

from .search_base import GREP_MAX_LINE_CHARS, GREP_MAX_MATCHES, GrepResult
from .traversal import Traversal

__all__ = [
    "GREP_MAX_FILES",
    "GREP_MAX_FILE_BYTES",
    "GREP_MAX_LINE_CHARS",
    "GREP_MAX_MATCHES",
    "GREP_MAX_SECONDS",
    "GREP_MAX_TOTAL_BYTES",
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
#: The TOTAL bytes one fallback search may read, across every file.
#:
#: The per-file and per-count limits multiply: 2 000 files of up to 4 MB is
#: 8 GB of reading for ONE `grep` call, which is not a bound a review should
#: find reassuring. This is the limit that actually holds, and the per-file one
#: stays as the cheap early exit for a single huge file.
GREP_MAX_TOTAL_BYTES = 200_000_000
#: The TOTAL wall time one fallback search may spend reading.
#:
#: A byte budget bounds the work; it does not bound the WAIT when the bytes are
#: slow (a network mount, a cold cache). Per-line regexes already have their own
#: bound, so this is the bound over the walk as a whole.
GREP_MAX_SECONDS = 20.0
#: How many bytes of one file it reads.
GREP_MAX_FILE_BYTES = 4_000_000


def grep(
    pattern: str,
    search: Path,
    workspace: Path,
    *,
    cancelled: threading.Event | None = None,
) -> GrepResult:
    """Search `search` for `pattern`, confined to `workspace`, within budget."""
    regex = _compile(pattern)
    matches: list[str] = []
    opened = 0
    read_bytes = 0
    started = time.monotonic()
    walk = _Walk(search)
    stop: Traversal | None = None

    for path in walk.files():
        if cancelled is not None and cancelled.is_set():
            # Checked per entry, not per match: a cancelled walk must give the
            # thread back promptly even while nothing matches.
            stop = Traversal.partial("the search was cancelled")
            break
        opened += 1
        if opened > GREP_MAX_FILES:
            stop = Traversal.partial(f"stopped at {GREP_MAX_FILES} files read")
            break
        if time.monotonic() - started > GREP_MAX_SECONDS:
            stop = Traversal.partial(f"the search stopped after its {GREP_MAX_SECONDS:g}s budget")
            break
        read = _read_text(path)
        if read is None:
            continue
        text, file_cut = read
        read_bytes += len(text)
        if read_bytes > GREP_MAX_TOTAL_BYTES:
            # The per-count and per-file limits together allow gigabytes; this
            # is the one that bounds what one call can actually cost.
            stop = Traversal.partial(f"the search read {GREP_MAX_TOTAL_BYTES} bytes and stopped")
            break
        if file_cut and stop is None:
            # Recorded, not fatal: the matches found so far are real, but the
            # file was not searched to the end, so the answer is partial.
            stop = Traversal.partial(f"{path.name} is larger than {GREP_MAX_FILE_BYTES} bytes")
        rel = _relative(path, workspace)
        try:
            for line_no, line in _matches(regex, text):
                if len(matches) >= GREP_MAX_MATCHES:
                    stop = Traversal.partial(f"stopped at {GREP_MAX_MATCHES} matches")
                    break
                matches.append(f"{rel}:{line_no}: {_cut(line)}")
        except _RegexTimeout:
            stop = Traversal.partial(f"the pattern ran out of its {REGEX_TIMEOUT:g}s budget")
            break
        if stop is not None:
            break

    # The WALK's own verdict counts too: its budget and its unreadable
    # directories are facts the loop above never sees.
    stop = walk.state if stop is None else walk.state.merge(stop)
    return GrepResult(matches=matches, traversal=stop)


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


class _Walk:
    """A streamed walk, with the reason it stopped kept ON THE WALK.

    The generator used to `return` at its budget and leave the caller to
    infer what happened from how many files came out. A tree of empty
    directories made that inference wrong: the walk hit its visit budget with
    almost no files yielded, and the caller reported a complete search. The
    reason belongs to the walk, not to a count the caller re-derives.
    """

    def __init__(self, search: Path) -> None:
        self.search = search
        self.state = Traversal.complete()
        self.visited = 0

    def files(self) -> Iterator[Path]:
        """Yield regular files under `search`, never following a symlink."""
        if self.search.is_symlink():
            self.state = Traversal.partial("the path is a symlink and was not followed")
            return
        if self.search.is_file():
            yield self.search
            return
        stack = [self.search]
        while stack:
            directory = stack.pop()
            try:
                # Streamed, and every entry counts — including a directory.
                with os.scandir(directory) as scanned:
                    for entry in scanned:
                        self.visited += 1
                        if self.visited > GREP_MAX_VISITED:
                            self.state = Traversal.partial(
                                f"the walk stopped at {GREP_MAX_VISITED} entries visited"
                            )
                            return
                        # `is_symlink` first: `is_file`/`is_dir` follow the link.
                        if entry.is_symlink():
                            continue
                        if entry.is_dir():
                            stack.append(Path(entry.path))
                        elif entry.is_file():
                            yield Path(entry.path)
            except OSError as exc:
                # An unreadable directory is NOT a budget: the tree may hold
                # anything, so the result cannot be called complete.
                self.state = self.state.merge(
                    Traversal.failed(f"cannot read {directory.name!r}: {exc.strerror or exc}")
                )


def _read_text(path: Path) -> tuple[str, bool] | None:
    """The first budget of the file as text, and whether the file was longer.

    The read is bounded, so a multi-gigabyte file costs the budget and no more.
    The second half of the answer is the one that was missing: reading
    `GREP_MAX_FILE_BYTES` and stopping looks EXACTLY like a file that ended
    there, so a match past the budget was reported as "no matches" — a
    confident wrong answer, which is the worst kind. One extra byte is read to
    tell the two apart.

    `None` means "not a text file", which is not an error and not a
    truncation either.
    """
    budget = GREP_MAX_FILE_BYTES
    try:
        with path.open("rb") as handle:
            data = handle.read(budget + 1)
    except OSError:
        return None
    try:
        text = data[:budget].decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text, len(data) > budget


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
