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

import contextlib
import ctypes
import os
import platform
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
#: How many bytes the reader may spend SKIPPING the rest of a line that is
#: longer than one read. shortcut: a line longer than this cannot be paged
#: past - the scan stops inside it and says so, because the alternative is
#: reading the whole line, which is gigabytes for a file with one huge line.
_SKIP_BYTE_BUDGET = 1 * 1024 * 1024

#: How many entries `list_dir` will name.
LIST_MAX_ENTRIES = 5_000
#: How many filesystem entries `list_dir` will visit before it gives up.
LIST_MAX_VISITED = 20_000


#: `errno` values meaning "this kernel does not HAVE `openat2`", so the caller
#: may fall back to the descriptor walk. Deliberately short (review R53):
#:
#: - `ENOSYS`: the syscall does not exist here.
#: - `EINVAL`: the kernel does not accept this `open_how` — an old kernel, or a
#:   caller-side mistake. A MISTAKE is not a reason to weaken the guarantee,
#:   which is exactly how the `mode` bug hid itself for a round; the caller's
#:   own tests now pin that the strong path is taken.
#:
#: **`EPERM` is NOT here.** It means a policy — seccomp, an LSM, a container —
#: DENIED the call. Falling back there would trade a kernel-enforced containment
#: guarantee for a weaker one precisely when a security layer objected, which is
#: the one moment that must fail closed.
_FALLBACK_ERRNOS = frozenset({38})  # ENOSYS

#: `openat2`'s "the result must stay inside the directory you gave me" flag.
#: This is the ONE guarantee a descriptor walk cannot give on its own: a
#: descriptor pins an INODE, and the directory that inode names can be renamed
#: out of the tree after it was opened (review P1, R50). `RESOLVE_BENEATH`
#: re-checks containment AT THE MOMENT OF THE CALL, inside the kernel.
_RESOLVE_BENEATH = 0x08
#: Refuse to follow a symlink ANYWHERE in the path, not only the last name.
_RESOLVE_NO_SYMLINKS = 0x04
#: `syscall(2)`'s `openat2` number, per architecture. Absent: `open_beneath`
#: refuses to create anything rather than silently weakening the guarantee.
_OPENAT2_NR = {"x86_64": 437, "aarch64": 437, "arm64": 437, "riscv64": 437}


class _OpenHow(ctypes.Structure):
    """`struct open_how` — the argument `openat2` takes instead of flags."""

    _fields_ = [
        ("flags", ctypes.c_uint64),
        ("mode", ctypes.c_uint64),
        ("resolve", ctypes.c_uint64),
    ]


def open_in_tree(root_fd: int, relative: str, flags: int, mode: int = 0o644) -> int:
    """Open `relative` under `root_fd`, refusing `..` and EVERY symlinked component.

    Three guarantees, each with the mechanism that provides it:

    - no `..` climbs out, and no symlink is followed anywhere in the path —
      `openat2(RESOLVE_NO_SYMLINKS|RESOLVE_BENEATH)` refuses both IN THE SYSCALL
      THAT OPENS THE OBJECT, so a component swapped under us cannot be followed
      (reviews P1, R51);
    - the same on kernels without `openat2`, by walking component by component
      with `O_NOFOLLOW` and rejecting `..`. The earlier fallback was a SINGLE
      `os.open(relative, O_NOFOLLOW, dir_fd=…)`, which protected only the final
      name — `sub/../../outside/x` and a symlinked parent both escaped, while the
      docstring claimed otherwise (review R51);
    - and NOT the "renamed out of the tree" case: resolution is relative to the
      descriptor, so a directory renamed elsewhere still accepts writes through
      it. Measured and pinned by a test; the docstring here said the opposite
      for one round, which is exactly the kind of claim that must not drift back.

    When neither mechanism is available the call is REFUSED. A silent weaker
    guarantee is the defect, not the absence of `openat2`.
    """
    if not relative or relative.startswith("/"):
        raise OSError(f"refusing a non-relative component: {relative!r}")
    parts = [part for part in relative.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        raise OSError(f"refusing to traverse {relative!r}")
    number = _OPENAT2_NR.get(platform.machine())
    if number is not None:
        try:
            # `mode` must be 0 unless the call CREATES something: the kernel
            # rejects a non-zero mode without `O_CREAT` with `EINVAL`, which this
            # function would read as "no openat2 here" and take the WEAKER
            # fallback for every parent resolution (review R52).
            #
            # `O_CREAT` is the ONLY creating flag checked, because it is the only
            # one this codebase passes. `O_TMPFILE` was here and made three
            # rounds of trouble: it is a flag VALUE (0o20200000) that CONTAINS
            # `O_DIRECTORY`, so every naïve mask said "creates" for an ordinary
            # directory open, and the EINVAL that followed looked exactly like
            # "no openat2" (reviews R52-R54). Nothing here opens a temporary
            # file, so the honest fix is to remove the branch rather than to keep
            # perfecting a case no caller has.
            how = _OpenHow(
                flags=flags,
                mode=mode if flags & os.O_CREAT else 0,
                resolve=_RESOLVE_BENEATH | _RESOLVE_NO_SYMLINKS,
            )
            result = ctypes.CDLL(None, use_errno=True).syscall(
                number,
                root_fd,
                "/".join(parts).encode(),
                ctypes.byref(how),
                ctypes.sizeof(how),
            )
        except (AttributeError, OSError):
            result = -1
        if result >= 0:
            return result
        errno = ctypes.get_errno()
        if errno not in _FALLBACK_ERRNOS:
            raise OSError(errno, os.strerror(errno))
    # No `openat2`: walk the components ourselves. The final one is opened with
    # the caller's flags and `O_NOFOLLOW`; every directory before it, with
    # `O_DIRECTORY | O_NOFOLLOW`.
    fd = root_fd
    opened: list[int] = []
    try:
        for part in parts[:-1]:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            opened.append(fd)
        return os.open(parts[-1], flags | os.O_NOFOLLOW, mode, dir_fd=fd)
    finally:
        for opened_fd in opened:
            os.close(opened_fd)


def open_beneath(directory: Path) -> int:
    """A descriptor for `directory`, opened one component at a time, no-follow.

    `resolve_path` checks a PATH and returns a `Path`; another process can swap
    a component for a symlink between that check and the syscall that uses it.
    `O_NOFOLLOW` protects ONE component, so opening the whole path in one call
    still traverses a symlinked ANCESTOR. Each component is therefore opened
    relative to the descriptor of the component above it: a swap is refused,
    and the descriptor that comes back names the directory actually checked.

    This FAILS CLOSED. A caller gets an `OSError` rather than a path it can use
    unsafely — the earlier shape in `_atomic_write` caught every error and
    carried on with path-based operations, so a refused symlink swap was
    exactly the input that re-enabled the unsafe path (reviews P2.3, R7).
    """
    raw = os.path.normpath(directory)
    anchor = Path(raw).anchor or "."
    rest = Path(raw).parts[1:] if os.path.isabs(raw) else Path(raw).parts
    fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in rest:
            if part in ("", "."):
                continue
            if part == "..":
                # Never walk upward: the caller's path was supposed to be
                # resolved already, and an unresolved ".." here would leave the
                # tree the check approved.
                raise OSError(f"refusing to traverse '..' in {directory}")
            deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = deeper
    except BaseException:
        os.close(fd)
        raise
    return fd


def ensure_directory(path: Path) -> None:
    """Create `path` and any missing parents, one component at a time.

    `mkdir(parents=True)` walks a PATH, so a component swapped for a symlink
    between the workspace check and the call creates the directory OUTSIDE the
    workspace — and a later refusal of the write does not undo that (review
    P2). Here every component is created with `dir_fd`, and an existing one is
    opened with `O_NOFOLLOW` instead of being trusted, so a swapped component
    stops the call before anything is created through it.
    """
    raw = os.path.normpath(path)
    anchor = Path(raw).anchor or "."
    rest = Path(raw).parts[1:] if os.path.isabs(raw) else Path(raw).parts
    fd = os.open(anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in rest:
            if part in ("", "."):
                continue
            if part == "..":
                raise OSError(f"refusing to traverse '..' in {path}")
            try:
                deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                # Absent: create it relative to the descriptor we verified, so
                # the new directory cannot land through a swapped component.
                os.mkdir(part, dir_fd=fd)
                deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = deeper
    except BaseException:
        os.close(fd)
        raise
    os.close(fd)


def open_file_beneath(path: Path, flags: int) -> int:
    """Open `path` relative to its verified parent, and insist it is a file.

    The parent is reached by `open_beneath`, so no component of it can be a
    symlink that appeared after the workspace check; the final name is opened
    with `O_NOFOLLOW` too, because the FILE itself can be swapped as well. The
    type is judged from the DESCRIPTOR (`fstat`), which is the only thing that
    cannot change under us, and the descriptor is what the caller reads or
    writes through — the path is never used again (review P3).
    """
    normalized = Path(os.path.normpath(path))
    name = normalized.name
    if not name:
        raise ValueError(f"not a file path: {path}")
    parent_fd = open_beneath(normalized.parent)
    try:
        handle = os.open(name, flags | os.O_NOFOLLOW, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    info = os.fstat(handle)
    if not stat.S_ISREG(info.st_mode):
        os.close(handle)
        raise ValueError(
            f"{name} is not a regular file ({_kind(info.st_mode)}); only files can be read"
            + (" — use list_dir for a directory" if stat.S_ISDIR(info.st_mode) else "")
        )
    return handle


def create_file_beneath(path: Path, mode: int = 0o644) -> int:
    """Create or truncate `path` relative to its verified parent, no-follow.

    The WRITE side of `open_file_beneath` (review P1). Writing through a path —
    `path.open("wb")`, `shutil.copyfile(src, dst)` — re-walks every component,
    so a directory swapped for a symlink between "where the parent is" and "open
    the file" writes OUTSIDE the tree that was checked. Here the parent is
    reached by descriptors with `O_NOFOLLOW`, and the final open uses
    `O_NOFOLLOW | O_CREAT`, so neither the components nor the name can be
    redirected.

    The returned descriptor is the caller's to close (usually via `os.fdopen`).
    """
    normalized = Path(os.path.normpath(path))
    name = normalized.name
    if not name or name in (".", ".."):
        raise ValueError(f"not a file path: {path}")
    parent_fd = open_beneath(normalized.parent)
    try:
        return open_in_tree(
            parent_fd,
            name,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
            mode,
        )
    finally:
        os.close(parent_fd)


def create_symlink_beneath(target: str, path: Path) -> None:
    """Create `path` as a symlink pointing at `target`, relative to its parent.

    The link is created with `dir_fd`, so a swapped parent component cannot
    place it outside the checked tree (review P1). `target` is the LINK TEXT and
    is deliberately not resolved: the caller decided that a link staying inside
    the repository should be reproduced as a link.
    """
    normalized = Path(os.path.normpath(path))
    name = normalized.name
    if not name or name in (".", ".."):
        raise ValueError(f"not a link path: {path}")
    parent_fd = open_beneath(normalized.parent)
    try:
        with contextlib.suppress(FileExistsError):
            os.symlink(target, name, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def create_in_tree(
    root_fd: int,
    relative: str,
    *,
    symlink_to: str | None = None,
    mode: int = 0o644,
) -> None:
    """Create `relative` under `root_fd`, refusing `..` and every symlink.

    The guarantees come from `open_in_tree`, and are exactly these: no `..`
    climbs out, no symlinked component is followed (including the final name),
    and a path outside the root is refused. All of it happens in the syscall
    that creates the object.

    What it does NOT do (measured, review R50/R51): stop a directory that is
    RENAMED out of the tree after it was opened. A descriptor names an inode, and
    an inode can move. That is a documented gap with its own test, not a claim
    this docstring makes — it made it for one round and the test caught it.

    `symlink_to` chooses between creating a file and creating a link; the link
    has no such syscall, so its PARENT is re-opened through the kernel check
    immediately before `os.symlink`, which is the closest kernel-verified point
    available for that operation.
    """
    parent, _, name = relative.rpartition("/")
    if not name:
        raise OSError(f"not a creatable path: {relative!r}")
    # A file directly under the root has NO parent component: `root_fd` is it.
    # `open_in_tree(root_fd, ".")` would be refused there, and rightly so.
    own_parent = bool(parent)
    parent_fd = root_fd
    if own_parent:
        parent_fd = open_in_tree(root_fd, parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if symlink_to is not None:
            with contextlib.suppress(FileExistsError):
                os.symlink(symlink_to, name, dir_fd=parent_fd)
            return
        # The file itself, again beneath the verified parent.
        handle = open_in_tree(parent_fd, name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        os.close(handle)
    finally:
        if own_parent:
            # `root_fd` belongs to the caller and must outlive this call.
            os.close(parent_fd)


def read_window_streaming(
    path: Path, *, offset: int, limit: int, max_chars: int = READ_MAX_CHARS
) -> str:
    """The window of `path` from 1-based `offset`, reading only what it needs.

    Memory is the window, not the file — and not one line of it. `for line in
    handle` would materialise a whole line before any budget applied, and a
    file with no newline in it is ONE line: 200 MB went straight into `raw`.
    `readline(size)` caps how much a single read can return, so an oversized
    line costs the budget and nothing more.

    A capped read can return PART of a line, so a fragment is not a line: the
    count advances only when a real line end was consumed (a newline, or the
    end of the file), and a line read in pieces is ONE line. The bytes spent
    on the lines BEFORE the window are budgeted, so a line longer than the
    budget cannot be paged past: the scan stops inside it and says so.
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
    #
    # `open_file_beneath`: the file is opened relative to a VERIFIED parent
    # descriptor, with `O_NOFOLLOW` on both the parent components and the file
    # itself, so a component swapped for a symlink after `resolve_path` is
    # refused instead of followed (review P3). The descriptor is what the read
    # uses; the path is not consulted again.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        handle_raw = open_file_beneath(path, flags)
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
        # The bytes the scan may still spend on the lines it does NOT show.
        skip_budget = _SKIP_BYTE_BUDGET
        # The line the scan stopped INSIDE, if the budget ran out: the file
        # goes on, but the next line was never reached.
        cut_line = 0
        while True:
            raw = handle.readline(read_size)
            if not raw:
                break
            ended = raw.endswith(b"\n")
            oversized = False
            if not ended:
                # The read hit its ceiling: the line continues, or the file
                # ended without a newline. Tell them apart without allocating.
                probe = handle.peek(1) if hasattr(handle, "peek") else b""
                oversized = bool(probe)
            next_line = line_no + 1
            if next_line < offset:
                # A line before the window has to be skipped WHOLE: a
                # fragment of it is not a line, and the next read must start
                # at the next line, or every line number after it is off by
                # one. The skip is what the budget bounds.
                line_no = next_line
                if oversized:
                    reached, spent = _skip_line(handle, read_size, skip_budget)
                    skip_budget -= spent
                    if not reached:
                        cut_line = next_line
                        break
                continue
            if shown_lines >= limit:
                total_unknown = True
                break
            line_no = next_line
            if not ended and not oversized:
                # The last line of a file that ends without a newline.
                raw = raw + b"\n"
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
        if cut_line:
            # The file goes on: the scan stopped INSIDE a line too long to
            # skip, so the requested line was never reached. That is not the
            # end of the file, and saying it was would be a lie.
            return f"[read_file: the scan budget ran out before line {offset} was reached]"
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


def _skip_line(handle: object, read_size: int, budget: int) -> tuple[bool, int]:
    """Consume the rest of an oversized line, within a byte budget.

    Returns whether the line's end was reached and how many bytes were spent.
    A budget that runs out leaves the file position INSIDE the line, so the
    caller cannot promise where the next line starts.
    """
    if budget <= 0:
        return False, 0
    spent = 0
    while True:
        chunk = handle.readline(read_size)  # type: ignore[attr-defined]
        if not chunk:
            # The end of the file: the line ends here.
            return True, spent
        spent += len(chunk)
        if chunk.endswith(b"\n"):
            return True, spent
        if spent >= budget:
            return False, spent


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
    # The walk keeps DIRECTORIES OPEN rather than re-opening them by path
    # (review R14). A path-based `scandir(directory)` re-walks the components
    # every time, so an ancestor swapped for a symlink between the workspace
    # check and a LATER `scandir` moved the rest of the walk outside the tree —
    # "we skip symlinks" only ever covered the entry we were looking at. A
    # descriptor, opened relative to its parent with `O_NOFOLLOW`, cannot be
    # re-pointed.
    #
    # The root is opened the same way, so the check and the traversal name the
    # same directory. When even that fails, nothing is claimed about the tree.
    try:
        stack: list[tuple[int, Path]] = [(open_beneath(root), root)]
    except OSError as exc:
        return [], Traversal.failed(f"cannot read {root.name!r}: {exc.strerror or exc}")
    try:
        while stack:
            fd, directory = stack.pop()
            try:
                with os.scandir(fd) as scanned:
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
                        state = _record(entry, root, lines, stack, fd, directory, state)
            except OSError as exc:
                # An unreadable directory is not a budget: the tree may hold
                # anything, so the listing cannot be called complete.
                state = state.merge(
                    Traversal.failed(f"cannot read {directory.name!r}: {exc.strerror or exc}")
                )
            finally:
                os.close(fd)
    finally:
        for fd, _directory in stack:
            os.close(fd)
    lines.sort()
    return lines, state


def _record(
    entry: os.DirEntry[str],
    root: Path,
    lines: list[str],
    stack: list[tuple[int, Path]],
    parent_fd: int,
    parent: Path,
    state: Traversal,
) -> Traversal:
    """Note one entry, queue a directory to walk, and report what was skipped.

    A directory is queued as a DESCRIPTOR opened from `parent_fd` with
    `O_NOFOLLOW`, not as a path to re-walk later: the entry could be replaced
    between the check and the walk, and a descriptor opened now cannot be.

    A directory that could not be opened is REPORTED (review R15). It used to
    be named and silently not entered, so the listing said "complete" while
    omitting whatever the directory held — the one claim a listing must not
    make falsely.
    """
    # `entry.path` is only the NAME when the directory was opened as a
    # descriptor, so the path is built from the directory we are walking.
    path = parent / entry.name
    if entry.is_symlink():
        # Named, but not entered: the caller sees it exists and is not asked
        # to follow it.
        lines.append(_relative(path, root) + "@")
        return state
    if entry.is_dir():
        lines.append(_relative(path, root) + "/")
        try:
            deeper = os.open(
                entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
        except OSError as exc:
            # It was named, and it is NOT entered: say so, or the listing is a
            # prefix that claims to be the whole tree.
            return state.merge(
                Traversal.partial(f"{_relative(path, root)} was not entered: {exc.strerror or exc}")
            )
        stack.append((deeper, path))
        return state
    lines.append(_relative(path, root))
    return state


def _relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()
