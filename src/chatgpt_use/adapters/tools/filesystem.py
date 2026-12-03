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

A `read_file` on something that is NOT a regular file is refused rather than
opened. A FIFO in the workspace used to block the read for ever: `open()` on a
fifo waits for a writer, so the tool hung and the model had no answer — no
error, no timeout, just a stuck turn (reproduced: still blocked after 3s, and
it stays blocked). A device node has the same problem with a worse ending, and
a directory raises an unhelpful `IsADirectoryError`. The check is the same
`fstat`-after-open discipline the token store uses, so it also covers a path
that is swapped between the stat and the open.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from .traversal import Traversal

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
#: The smallest single read `read_file` will do, so a tiny window still gets
#: whole lines; and the ceiling past which one line is reported as cut.
_LINE_READ_FLOOR = 64_000

#: How many entries `list_dir` will name.
LIST_MAX_ENTRIES = 5_000
#: How many filesystem entries `list_dir` will visit before it gives up.
LIST_MAX_VISITED = 20_000


def read_window_streaming(
    path: Path, *, offset: int, limit: int, max_chars: int = READ_MAX_CHARS
) -> str:
    """The window of `path` from 1-based `offset`, reading only what it needs.

    Memory is the window, not the file — and not one line of it. `for line in
    handle` would materialise a whole line before any budget applied, and a
    file with no newline in it is ONE line: 200 MB went straight into `raw`.
    `readline(size)` caps how much a single read can return, so an oversized
    line costs the budget and nothing more.
    """
    if offset < 1:
        offset = 1
    out: list[str] = []
    chars = 0
    last = offset - 1
    total_unknown = False
    shown_lines = 0
    # A generous ceiling per read: enough for any realistic line, small enough
    # that a pathological one cannot allocate the file.
    read_size = max(_LINE_READ_FLOOR, max_chars * 4)
    # `O_NONBLOCK` makes the OPEN itself safe: without it, opening a FIFO waits
    # for a writer and the tool hangs before any check can run. With it the
    # open returns at once and the `fstat` below refuses what is not a file.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        handle_raw = os.open(path, flags)
    except OSError as exc:
        raise ValueError(f"read_file: cannot open {path.name}: {exc.strerror or exc}") from None
    # The type is decided from the DESCRIPTOR, and it has to be decided HERE:
    # `os.fdopen` itself refuses a directory, so a check after it never runs and
    # the caller gets a bare `IsADirectoryError` instead of an answer it can act
    # on. `os.close` is not needed on the refusal path because `fdopen` owns the
    # descriptor only when it succeeds.
    info = os.fstat(handle_raw)
    if not stat.S_ISREG(info.st_mode):
        os.close(handle_raw)
        raise ValueError(
            f"read_file: {path.name} is not a regular file "
            f"({_kind(info.st_mode)}); only files can be read"
            + (" — use list_dir for a directory" if stat.S_ISDIR(info.st_mode) else "")
        )
    with os.fdopen(handle_raw, "rb") as handle:
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(
                f"read_file: {path.name} is not a regular file "
                f"({_kind(info.st_mode)}); only files can be read"
                + (" — use list_dir for a directory" if stat.S_ISDIR(info.st_mode) else "")
            )
        line_no = 0
        while True:
            raw = handle.readline(read_size)
            if not raw:
                break
            line_no += 1
            if line_no < offset:
                continue
            if shown_lines >= limit:
                total_unknown = True
                break
            ended = raw.endswith(b"\n")
            if not ended:
                # The read hit its ceiling: the line continues, or the file
                # ended without a newline. Tell them apart without allocating.
                probe = handle.peek(1) if hasattr(handle, "peek") else b""
                oversized = bool(probe)
                if oversized:
                    rest = _skip_line(handle, read_size)
                    total_unknown = total_unknown or rest
                raw = raw + (b"\n" if not oversized else b"")
            line = raw.decode("utf-8", errors="replace")
            if chars + len(line) > max_chars and shown_lines > 0:
                total_unknown = True
                break
            if len(line) > max_chars - chars:
                head = line[: max_chars - chars]
                out.append(head + "…[line truncated]\n")
                chars += len(head)
                last = line_no
                total_unknown = True
                break
            out.append(line)
            chars += len(line)
            shown_lines += 1
            last = line_no
        if not total_unknown:
            total_unknown = bool(handle.readline(1))

    if offset > last and not out:
        # An EMPTY file has no line 1 to be past the end OF: reading it is a
        # successful read of nothing. Only an offset beyond a file that has
        # lines is a caller error. (Observed: `read_file` on an empty file
        # raised "offset 1 is past the end of the file", which reads as a bug
        # in the caller rather than as an empty file.)
        if line_no == 0 and offset == 1:
            return ""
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


def _kind(mode: int) -> str:
    """The kind of thing at a path, for the refusal message."""
    if stat.S_ISFIFO(mode):
        return "a named pipe"
    if stat.S_ISDIR(mode):
        return "a directory"
    if stat.S_ISCHR(mode):
        return "a character device"
    if stat.S_ISBLK(mode):
        return "a block device"
    if stat.S_ISSOCK(mode):
        return "a socket"
    if stat.S_ISLNK(mode):
        return "a symlink"
    return "not a regular file"


def _skip_line(handle: object, read_size: int) -> bool:
    """Consume the rest of an oversized line. Returns True when one was cut."""
    while True:
        chunk = handle.readline(read_size)  # type: ignore[attr-defined]
        if not chunk:
            return True
        if chunk.endswith(b"\n"):
            return True


def walk_entries(root: Path, *, max_entries: int = LIST_MAX_ENTRIES) -> tuple[list[str], Traversal]:
    """The entries under `root`, relative to it, up to a budget.

    Returns the names and how much of the tree was actually read — the same
    vocabulary `grep` and the skill tools use, because the caller has to tell
    a budget apart from an error. `list_dir` used to get a `bool` that folded
    an unreadable directory into "the budget cut it", which is a different fact.

    Symlinks are never followed: a listing must not be a way to enumerate
    outside the workspace, and a link loop must not hang the walk.
    """
    lines: list[str] = []
    visited = 0
    state = Traversal.complete()
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            # `scandir` is an iterator: a directory with a million entries is
            # visited until the budget, not materialised whole first.
            with os.scandir(directory) as scanned:
                for entry in scanned:
                    visited += 1
                    if visited > LIST_MAX_VISITED or len(lines) >= max_entries:
                        state = state.merge(
                            Traversal.partial(
                                f"the listing stopped at {max_entries} entries "
                                f"({LIST_MAX_VISITED} directories visited)"
                            )
                        )
                        lines.sort()
                        return lines, state
                    _record(entry, root, lines, stack)
        except OSError as exc:
            # An unreadable directory is not a budget: the tree may hold
            # anything, so the listing cannot be called complete.
            state = state.merge(
                Traversal.failed(f"cannot read {directory.name!r}: {exc.strerror or exc}")
            )
    lines.sort()
    return lines, state


def _record(entry: os.DirEntry[str], root: Path, lines: list[str], stack: list[Path]) -> None:
    """Note one entry, and queue a directory to walk."""
    if entry.is_symlink():
        # Named, but not entered: the caller sees it exists and is not asked
        # to follow it.
        lines.append(_relative(Path(entry.path), root) + "@")
        return
    if entry.is_dir():
        lines.append(_relative(Path(entry.path), root) + "/")
        stack.append(Path(entry.path))
    else:
        lines.append(_relative(Path(entry.path), root))


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()
