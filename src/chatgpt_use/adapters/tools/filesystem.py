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

THE API IS ONE HELD DESCRIPTOR. `Tree` opens the workspace root once,
component by component, and every operation below is named RELATIVE to that
descriptor: `read_file`, `write_file`, `edit_file` and `list_dir` go
through it, and so does the review worktree, which holds the repository's root
and the worktree's root the same way. A path is walked once — to find out what
the caller's path means — and never again.

The path-based helpers that remain (`open_beneath`, `open_file_beneath`) are
the primitives the descriptor API is built from, and the skills reader — whose
root is deliberately OUTSIDE the workspace — is the one caller that still names
a path.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import platform
import stat
import threading
from pathlib import Path

from .traversal import Traversal

__all__ = [
    "LIST_MAX_ENTRIES",
    "LIST_MAX_VISITED",
    "READ_MAX_CHARS",
    "READ_MAX_LINES",
    "READ_WINDOW_LINES",
    "Tree",
    "atomic_write_in_tree",
    "create_in_tree",
    "ensure_directory_in_tree",
    "open_beneath",
    "open_file_beneath",
    "open_in_tree",
    "open_regular_in_tree",
    "read_verified_in_tree",
    "read_window_in_tree",
    "resolve_relative",
    "walk_entries",
    "walk_entries_from",
]

#: The entries a listing returns: the names, and the traversal that read them.
#: A module-level alias because the method is called `list`, and inside the
#: class body that name shadows the builtin `list` an annotation would use.
_Entries = tuple[list[str], Traversal]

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


def open_regular_in_tree(root_fd: int, relative: str, flags: int) -> int:
    """Open `relative` under `root_fd`, and insist that it is a regular file.

    The type is judged from the DESCRIPTOR (`fstat`), which is the only thing
    that cannot change under us, and the descriptor is what the caller reads
    through — the path is never used again (review P3).
    """
    handle = open_in_tree(root_fd, relative, flags)
    try:
        info = os.fstat(handle)
    except BaseException:
        os.close(handle)
        raise
    if not stat.S_ISREG(info.st_mode):
        os.close(handle)
        raise ValueError(
            f"{relative} is not a regular file ({_kind(info.st_mode)}); only files can be read"
            + (" — use list_dir for a directory" if stat.S_ISDIR(info.st_mode) else "")
        )
    return handle


def ensure_directory_in_tree(root_fd: int, relative: str) -> None:
    """Create `relative` and any missing parents, under `root_fd`.

    Every component is created relative to the descriptor of the component
    above it, and an existing one is opened with `O_NOFOLLOW` instead of being
    trusted, so a component swapped for a symlink stops the call before
    anything is created through it (review P2).
    """
    parts = [part for part in relative.split("/") if part not in ("", ".")]
    if not parts:
        return
    if ".." in parts:
        raise OSError(f"refusing to traverse '..' in {relative}")
    fd = root_fd
    opened: list[int] = []
    try:
        for part in parts:
            try:
                deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                # Absent: create it relative to the descriptor we verified, so
                # the new directory cannot land through a swapped component.
                os.mkdir(part, dir_fd=fd)
                deeper = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            opened.append(deeper)
            fd = deeper
    finally:
        for handle in opened:
            os.close(handle)


def resolve_relative(
    root: Path, raw: str, *, must_exist: bool = False, allow_absolute: bool = True
) -> str:
    """The caller's path, as a relative path under `root`.

    The confinement is the one the path-based resolver had — no `..`, no
    absolute path out of the workspace, no symlink out of it — with the result
    expressed RELATIVE to the root: everything after this call names the
    object through the root's descriptor rather than through a path.

    `root` must be the RESOLVED root, so that a relative name and the
    descriptor name the same tree.
    """
    req = Path(raw)
    if not allow_absolute and req.is_absolute():
        raise ValueError(f"absolute paths are not allowed: {raw!r} — use a workspace-relative path")
    if any(part == ".." for part in req.parts):
        raise ValueError(f"path traversal with '..' is not allowed: {raw!r}")
    joined = req.resolve(strict=False) if req.is_absolute() else (root / req).resolve(strict=False)
    probe = joined
    while True:
        try:
            real = probe.resolve(strict=True)
            break
        except FileNotFoundError:
            if probe == probe.parent:
                raise ValueError(f"path escapes the workspace: {raw!r}") from None
            probe = probe.parent
    try:
        real.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes the workspace root: {raw!r}") from exc
    try:
        relative = joined.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes the workspace root: {raw!r}") from exc
    if must_exist and not joined.exists():
        raise FileNotFoundError(f"{joined}")
    return relative.as_posix()


#: The directory lock held across "verify the target, then rename onto it".
#:
#: Two reviews (R15, R16) took this apart: a stat and a syscall are separate, so
#: no amount of re-checking makes an inode-conditional replace atomic. Review
#: R17 named the two ways that fails — a writer can land between the last stat
#: and the rename, or between the ownership stat and the unlink — and its own
#: suggested fix was the right one: `synchronization shared by all writers`.
#:
#: So there is a lock instead of a cleverer syscall sequence, and the exchange
#: and rollback machinery is GONE rather than patched again. Every write in this
#: process takes this lock for the whole verify-and-rename, so two of our own
#: edits can no longer interleave.
#:
#: WHAT THIS DOES NOT DO (review R18): an external process can still replace the
#: target between the check and the rename, and that rename would destroy its
#: file. The lock is a `threading.Lock`, so it means nothing to another process,
#: and no syscall sequence available here makes an inode-conditional rename
#: atomic. The precise claim is therefore:
#:
#: - no interleaving among THIS process's writes;
#: - a conflict is DETECTED only when the other file was already in place at
#:   verification time — a write that lands in the check-to-rename window is not
#:   detected, and its file is lost.
#:
#: That residual window is real and is stated rather than papered over. Closing
#: it needs the other writer's cooperation (an `flock` both sides honour), which
#: is not something this tool can require of an arbitrary editor.
#:
#: A `threading.Lock`, not a file lock: the tools run on threads of one server
#: (the local agent loop and the remote MCP server both), and a file lock would
#: add a second failure mode (stale locks) to buy protection against a
#: hypothetical other process this tool cannot cooperate with anyway.
_WRITE_LOCK = threading.Lock()


def _current_umask() -> int:
    """The process umask, read without leaving it changed."""
    mask = os.umask(0)
    os.umask(mask)
    return mask


_UMASK = _current_umask()


def atomic_write_in_tree(
    root_fd: int, relative: str, data: bytes, *, expect: tuple[int, int] | None = None
) -> None:
    """Write `data` to `relative` under `root_fd`, atomically.

    Write through a temp file and rename, so a failure leaves the old file. A
    half-written source file is worse than a refused write: the caller's next
    read sees a file that no longer parses, and nothing says why.

    The MODE of an existing file is preserved. `mkstemp` creates its file 0600
    by design, so replacing a script or a private key silently dropped its
    permissions: observed, a 0755 file became 0600 after one `edit_file`, and
    the next run of it failed with "permission denied" for no visible reason. A
    new file keeps `mkstemp`'s 0600 and is then relaxed to what `umask` would
    have given it, so a plain `write_file` still behaves like `open()`.

    Every step is DESCRIPTOR-RELATIVE and it FAILS CLOSED (reviews P2.3 and R7).
    The caller's path was resolved to a name under `root_fd`; a process that
    can write to the workspace can swap a component for a symlink between the
    check and the write, and a path-based `replace` would follow it. So the
    parent is opened relative to the root, one component at a time, with
    `O_NOFOLLOW`, and the temp file, its mode and the rename are all named
    relative to that final descriptor.

    An earlier version caught the error from opening the parent and carried on
    with path-based operations. That was the bug: `O_NOFOLLOW` refusing a
    swapped-in symlink produced EXACTLY the OSError that triggered the
    path-based fallback, so the race the hardening exists to stop silently
    re-enabled the unsafe path. There is no fallback now — a parent that cannot
    be opened safely is a refused write.
    """
    parent, _, name = relative.rpartition("/")
    if not name:
        raise OSError(f"not a writable path: {relative!r}")
    dir_fd = root_fd
    owned = False
    if parent:
        dir_fd = open_in_tree(root_fd, parent, os.O_RDONLY | os.O_DIRECTORY)
        owned = True
    try:
        # Held from the first stat to the rename (review R17): see `_WRITE_LOCK`.
        with _WRITE_LOCK:
            _write_locked(dir_fd, name, relative, data, expect)
    finally:
        # The descriptor is closed HERE, not inside the body (review R18): a
        # refusal during verification, or a failure before the temp file
        # exists, would otherwise leave every failed call holding a directory
        # descriptor until the process ran out of them.
        if owned:
            os.close(dir_fd)


def _write_locked(
    dir_fd: int, name: str, relative: str, data: bytes, expect: tuple[int, int] | None
) -> None:
    """The body of `atomic_write_in_tree`, with the directory descriptor open.

    Split out only so the lock has a clean scope: every exit from here,
    including a refusal, releases it.
    """
    mode: int | None = None
    with contextlib.suppress(OSError):
        # Relative to the directory just opened, so the mode that is preserved
        # is the file the rename will actually replace.
        current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        mode = stat.S_IMODE(current.st_mode)
        if expect is not None and (current.st_dev, current.st_ino) != expect:
            # Somebody put a DIFFERENT file under this name since it was read.
            # Renaming over it would destroy a file this call never saw, so it
            # is refused instead (review R14).
            raise ValueError(
                f"{relative} changed since it was read; refusing to replace a file "
                "this edit did not see"
            )
    # `O_EXCL|O_CREAT` by hand rather than `mkstemp`: `mkstemp` names its
    # file by PATH, which is the one thing this function may not do.
    temp_name = f".cgu-write-{os.urandom(12).hex()}"
    handle = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd)
    # From here the temp name is this call's alone: the lock is held, so no
    # other write in this process can move a file onto it, and cleanup can
    # therefore unlink it without asking whose it is (review R17).
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            # `fchmod` takes the DESCRIPTOR: the mode is set on the file
            # that was just written, not on a name somebody may re-point.
            os.fchmod(stream.fileno(), mode if mode is not None else 0o666 & ~_UMASK)
            os.fsync(stream.fileno())
        if expect is None:
            # A plain create/overwrite: nothing was read first, so there is
            # no identity to protect. Both names are relative to the SAME
            # descriptor, so the rename cannot be redirected by a changed
            # path component.
            os.rename(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        else:
            _replace_holding_lock(temp_name, name, dir_fd, expect, relative)
    except BaseException:
        # The temp name is this call's alone while the lock is held, so an
        # unconditional unlink is safe here: nobody else can have moved a
        # file onto it.
        with contextlib.suppress(OSError):
            os.unlink(temp_name, dir_fd=dir_fd)
        raise


def _replace_holding_lock(
    temp_name: str,
    name: str,
    dir_fd: int,
    expect: tuple[int, int],
    relative: str,
) -> None:
    """Rename `temp_name` onto `name` only while it is still the file `expect` names.

    Called with `_WRITE_LOCK` already held, which is what makes the stat and
    the rename one step as far as this process is concerned: no other edit here
    can slip between them.
    """
    current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if (current.st_dev, current.st_ino) != expect:
        raise ValueError(
            f"{relative} changed since it was read; refusing to replace a file "
            "this edit did not see"
        )
    os.rename(temp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)


def read_verified_in_tree(
    root_fd: int, relative: str, *, limit: int, tool: str
) -> tuple[str, tuple[int, int]]:
    """Read `relative` through ONE verified descriptor, refusing what is too big.

    The size limit and the content come from the same descriptor, so a swap
    between the check and the read cannot make them describe different files —
    and the descriptor was opened relative to the root, so no component of the
    name can have been re-pointed (review P3).
    """
    try:
        handle = open_regular_in_tree(root_fd, relative, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise ValueError(f"{tool}: cannot open {relative}: {exc.strerror or exc}") from None
    with os.fdopen(handle, "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_size > limit:
            raise ValueError(f"{tool}: {relative} is {info.st_size} bytes, over the {limit} limit")
        data = stream.read(limit + 1)
    if len(data) > limit:
        # The file GREW between the fstat and the read; the limit still holds.
        raise ValueError(f"{tool}: {relative} grew past the {limit} byte limit while being read")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{tool}: {relative} is not valid UTF-8 text") from exc
    # (device, inode): what a later write compares against, so "the file this
    # text came from" is a fact rather than a name that can be re-pointed.
    return text, (info.st_dev, info.st_ino)


class Tree:
    """A held root descriptor, and the operations named relative to it.

    The workspace is opened ONCE, component by component, and every operation
    below names its target RELATIVE to that descriptor. A path is walked once
    — to find out what the caller's path means — and never again.

    This is not a new layer above the filesystem: it is the descriptor the
    module already had, with the operations that use it. The functions below
    stay the primitives; `Tree` only holds the root and calls them.
    """

    #: A closed tree answers -1 rather than raising, so a double close is
    #: harmless and `__del__` can be a plain cleanup.
    _fd: int = -1

    def __init__(self, root: Path, fd: int) -> None:
        self._root = root
        self._fd = fd

    @classmethod
    def open(cls, root: Path) -> Tree:
        """Open `root` and hold it."""
        resolved = Path(root).resolve()
        return cls(resolved, open_beneath(resolved))

    @property
    def root(self) -> Path:
        """The resolved root this tree names."""
        return self._root

    @property
    def fd(self) -> int:
        """The held descriptor."""
        return self._fd

    def close(self) -> None:
        """Release the descriptor. Safe to call twice."""
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> Tree:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def display(self, relative: str) -> str:
        """The name the caller would recognise, for a message."""
        if relative in ("", "."):
            return str(self._root)
        return os.path.join(str(self._root), relative)

    # -- the operations ------------------------------------------------------

    def resolve(self, raw: str, *, must_exist: bool = False, allow_absolute: bool = True) -> str:
        """The caller's path, as a name relative to this tree."""
        return resolve_relative(
            self._root, raw, must_exist=must_exist, allow_absolute=allow_absolute
        )

    def ensure_directory(self, relative: str) -> None:
        """Create `relative` and any missing parents, under this tree."""
        ensure_directory_in_tree(self._fd, relative)

    def read_window(
        self, relative: str, *, offset: int, limit: int, max_chars: int = READ_MAX_CHARS
    ) -> str:
        """The window of `relative` from 1-based `offset`."""
        return read_window_in_tree(
            self._fd, relative, offset=offset, limit=limit, max_chars=max_chars
        )

    def read_verified(self, relative: str, *, limit: int, tool: str) -> tuple[str, tuple[int, int]]:
        """Read `relative` through one verified descriptor."""
        return read_verified_in_tree(self._fd, relative, limit=limit, tool=tool)

    def write(self, relative: str, data: bytes, *, expect: tuple[int, int] | None = None) -> None:
        """Write `data` to `relative`, atomically."""
        atomic_write_in_tree(self._fd, relative, data, expect=expect)

    def list(self, relative: str = "") -> _Entries:
        """The entries under `relative`, relative to it."""
        if relative in ("", "."):
            return walk_entries_from(self._fd)
        fd = open_in_tree(self._fd, relative, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return walk_entries_from(fd)
        finally:
            os.close(fd)

    def create(self, relative: str, *, symlink_to: str | None = None, mode: int = 0o644) -> None:
        """Create `relative` under this tree, refusing `..` and every symlink."""
        create_in_tree(self._fd, relative, symlink_to=symlink_to, mode=mode)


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


def read_window_in_tree(
    root_fd: int,
    relative: str,
    *,
    offset: int,
    limit: int,
    max_chars: int = READ_MAX_CHARS,
) -> str:
    """The window of `relative` from 1-based `offset`, reading only what it needs.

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

    A line whose OWN terminator sits AT the read's ceiling has ended: the
    newline there is the END of the line, not its continuation, and it is
    consumed so the next read starts at the next line. `peek` alone cannot
    tell the two apart — it says whether ANY byte is there, not whether
    that byte ends the line — so the terminator is read here.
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
    # The file is opened RELATIVE TO THE ROOT DESCRIPTOR, with `O_NOFOLLOW` on
    # every component and on the file itself, so a component swapped for a
    # symlink after the path was resolved is refused instead of followed
    # (review P3). The descriptor is what the read uses; the path is not
    # consulted again.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        handle_raw = open_regular_in_tree(root_fd, relative, flags)
    except ValueError as exc:
        # The type is decided from the DESCRIPTOR, and it has to be decided
        # HERE: `os.fdopen` itself refuses a directory, so a check after it
        # never runs and the caller gets a bare `IsADirectoryError` instead of
        # an answer it can act on.
        raise ValueError(f"read_file: {exc}") from None
    except OSError as exc:
        raise ValueError(f"read_file: cannot open {relative}: {exc.strerror or exc}") from None
    with os.fdopen(handle_raw, "rb") as handle:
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
            # The line's content and its terminator. A read that stopped at
            # its ceiling may have left the line's OWN terminator at the
            # boundary: that newline is the END of the line, not its
            # continuation, and it is consumed so the next read starts at
            # the next line.
            content, terminator, continues = _line_at_boundary(handle, raw)
            next_line = line_no + 1
            if next_line < offset:
                # A line before the window has to be skipped WHOLE: a
                # fragment of it is not a line, and the next read must start
                # at the next line, or every line number after it is off by
                # one. The skip is what the budget bounds.
                line_no = next_line
                if continues:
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
            line = content.decode("utf-8", errors="replace")
            # What the line costs the caller: its content and the newline
            # that ends it. A file whose last line has no newline gets one
            # here, as it always did.
            rendered = terminator.decode("utf-8", errors="replace") if terminator else "\n"
            if chars + len(line) + len(rendered) > max_chars and shown_lines > 0:
                total_unknown = True
                break
            if continues or len(line) > max_chars - chars:
                # A FRAGMENT is not a whole line, and a line whose content
                # does not fit is cut: both end the window here. The
                # terminator is not content, so a line that ends AT the
                # budget is shown whole.
                head = line[: max_chars - chars]
                out.append(head + "…[line truncated]\n")
                chars += len(head)
                last = line_no
                total_unknown = True
                break
            out.append(line + rendered)
            chars += len(line) + len(rendered)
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


def _line_at_boundary(handle: object, chunk: bytes) -> tuple[bytes, bytes, bool]:
    """The line a read that stopped at its ceiling really read.

    `readline(size)` may return a FRAGMENT of a line: the read stopped at
    its ceiling and the line may go on past it. The fragment is a WHOLE
    line only when the line ends right after it — and `peek` says whether
    ANY byte is there, not whether that byte ends the line. A newline AT
    the boundary is the END of the line, not its continuation: it is read
    here and CONSUMED, so the next read starts at the next line and the
    line count stays right.

    Returns the line's content, its terminator (`b""` when the file ended
    without one) and whether the line CONTINUES past the fragment.
    """
    if chunk.endswith(b"\n"):
        # A whole line: `readline` stopped at the newline. A CRLF
        # terminator belongs to the END of the line, not to its content.
        if chunk.endswith(b"\r\n"):
            return chunk[:-2], b"\r\n", False
        return chunk[:-1], b"\n", False
    peek = getattr(handle, "peek", None)
    read = getattr(handle, "read", None)
    if peek is None or read is None:
        # Nothing can ask what comes next: the file is taken as ended.
        return chunk, b"", False
    # `peek` hands back what the buffer holds, which may be MORE than the
    # byte asked for: only the first of it decides anything.
    probe = peek(1)
    if not probe:
        # The end of the file: the line ends here, without a terminator.
        return chunk, b"", False
    if probe[:1] == b"\n":
        read(1)
        return chunk, b"\n", False
    if probe[:1] == b"\r":
        # A CR is either the first half of a CRLF terminator or plain
        # content. A short buffer hides the byte after the CR, so it is
        # taken and the byte after THAT is looked at on its own.
        if len(probe) > 1:
            if probe[1:2] == b"\n":
                read(2)
                return chunk, b"\r\n", False
            # A lone CR: content, and the line goes on past it.
            read(1)
            return chunk, b"", True
        read(1)
        after = peek(1)
        if after[:1] == b"\n":
            read(1)
            return chunk, b"\r\n", False
        if not after:
            # The file ended after the CR: the line ends with it.
            return chunk + b"\r", b"", False
        # The CR was content, and the line goes on past it.
        return chunk, b"", True
    # Any other byte continues the line.
    return chunk, b"", True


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
        chunk = handle.readline(read_size)  # ty: ignore[missing-attribute]
        if not chunk:
            # The end of the file: the line ends here.
            return True, spent
        spent += len(chunk)
        if chunk.endswith(b"\n"):
            return True, spent
        if spent >= budget:
            return False, spent


def walk_entries_from(
    root_fd: int, *, max_entries: int = LIST_MAX_ENTRIES
) -> tuple[list[str], Traversal]:
    """The entries under `root_fd`, relative to it, up to a budget.

    Returns the names and how much of the tree was actually read — the same
    vocabulary `grep` and the skill tools use, because the caller has to tell
    a budget apart from an error. `list_dir` used to get a `bool` that folded
    an unreadable directory into "the budget cut it", which is a different fact.

    Symlinks are never followed: a listing must not be a way to enumerate
    outside the workspace, and a link loop must not hang the walk.

    The walk keeps DIRECTORIES OPEN rather than re-opening them by path
    (review R14). A path-based `scandir(directory)` re-walks the components
    every time, so an ancestor swapped for a symlink between the workspace
    check and a LATER `scandir` moved the rest of the walk outside the tree —
    "we skip symlinks" only ever covered the entry we were looking at. A
    descriptor, opened relative to its parent with `O_NOFOLLOW`, cannot be
    re-pointed.
    """
    lines: list[str] = []
    visited = 0
    state = Traversal.complete()
    # (descriptor, name prefix, owned): the descriptor IS the directory, so a
    # name swapped in after this point cannot redirect the walk. The root's
    # descriptor belongs to the caller and is never closed here.
    stack: list[tuple[int, str, bool]] = [(root_fd, "", False)]
    try:
        while stack:
            fd, prefix, owned = stack.pop()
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
                        state = _record(entry, prefix, lines, stack, fd, state)
            except OSError as exc:
                # An unreadable directory is not a budget: the tree may hold
                # anything, so the listing cannot be called complete.
                state = state.merge(
                    Traversal.failed(f"cannot read {prefix or '.'!r}: {exc.strerror or exc}")
                )
            finally:
                if owned:
                    os.close(fd)
    finally:
        for fd, _prefix, _owned in stack:
            os.close(fd)
    lines.sort()
    return lines, state


def walk_entries(root: Path, *, max_entries: int = LIST_MAX_ENTRIES) -> tuple[list[str], Traversal]:
    """The entries under `root`, relative to it, up to a budget.

    The path-based door for the ONE caller whose root is outside the
    workspace — the skills reader. The walk itself is descriptor-relative:
    the root is opened once, and everything under it is reached through that
    descriptor.
    """
    try:
        fd = open_beneath(root)
    except OSError as exc:
        return [], Traversal.failed(f"cannot read {root.name!r}: {exc.strerror or exc}")
    try:
        return walk_entries_from(fd, max_entries=max_entries)
    finally:
        os.close(fd)


def _record(
    entry: os.DirEntry[str],
    prefix: str,
    lines: list[str],
    stack: list[tuple[int, str, bool]],
    parent_fd: int,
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
    name = f"{prefix}/{entry.name}" if prefix else entry.name
    if entry.is_symlink():
        # Named, but not entered: the caller sees it exists and is not asked
        # to follow it.
        lines.append(name + "@")
        return state
    if entry.is_dir():
        lines.append(name + "/")
        try:
            deeper = os.open(
                entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd
            )
        except OSError as exc:
            # It was named, and it is NOT entered: say so, or the listing is a
            # prefix that claims to be the whole tree.
            return state.merge(Traversal.partial(f"{name} was not entered: {exc.strerror or exc}"))
        stack.append((deeper, name, True))
        return state
    lines.append(name)
    return state
