"""The cross-process lock, at OS level (issues #4, #5, #6).

Every test here uses a second *process*: a lock is a property of the
operating system, not of a Python object, so a test that only opens the file
twice in one process proves nothing. The holders are fake — they take the
lock and hold it — and they never reach Chrome, chatgpt.com or the user's
profile.

The waits are bounded and the synchronisation is through marker files, so
the suite cannot hang CI.

The cross-implementation check (`the_rust_lock_and_the_python_lock_exclude_each_other`)
lived in the Rust suite while both implementations existed, and went with it.
What it protected is still pinned here, by the holders below: they take the
lock the way the other side would — `flock` on POSIX, `LockFileEx` over the
whole file on Windows — so the primitives still have to agree.
"""

from __future__ import annotations

import asyncio
import errno
import os
import subprocess
import sys
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.domain.errors import AppError, ErrorKind
from chatgpt_use.infrastructure import surface_lock
from chatgpt_use.infrastructure.surface_lock import SurfaceLock, holder_label

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.os

#: A fake holder: it takes the surface lock, says so, and holds it until it
#: is told to let go.
HOLDER = r'''
"""A fake holder of the surface lock."""
import asyncio
import os
import sys
import time
from pathlib import Path

from chatgpt_use.infrastructure.surface_lock import SurfaceLock


async def main():
    lock_path, held, release = (Path(arg) for arg in sys.argv[1:4])
    lock = SurfaceLock(lock_path)
    await lock.acquire()
    held.write_text(str(os.getpid()))
    while not release.exists():
        time.sleep(0.02)
    lock.release()


asyncio.run(main())
'''

#: A fake session: it takes the lock, says that it started, works, and says
#: that it is done. It announces itself first and waits for the go, so the
#: test starts the two of them together and they really do contend.
SESSION = r'''
"""A fake session that drives the shared surface."""
import asyncio
import os
import sys
import time
from pathlib import Path

from chatgpt_use.infrastructure.surface_lock import SurfaceLock


async def main():
    lock_path, log, ready, go, release, contended = (Path(arg) for arg in sys.argv[1:7])
    ready.mkdir(parents=True, exist_ok=True)
    (ready / str(os.getpid())).write_text("ready")
    while not go.exists():
        time.sleep(0.02)
    contended.mkdir(parents=True, exist_ok=True)

    def probe():
        # The callback is polled only inside the contention loop, so a marker
        # written here proves that this session tried to take the lock and
        # was blocked by the other one.
        (contended / str(os.getpid())).write_text("contended")
        return False

    lock = SurfaceLock(lock_path, cancelled=probe)
    await lock.acquire()
    with log.open("a") as handle:
        handle.write(f"start {os.getpid()}\n")
    # Hold the surface until the test lets go: the other session has to wait
    # for us, and the test has to be able to see that it waits.
    while not release.exists():
        time.sleep(0.02)
    with log.open("a") as handle:
        handle.write(f"end {os.getpid()}\n")
    lock.release()


asyncio.run(main())
'''

#: A holder that takes the lock the way the Rust binary does on Windows:
#: `LockFileEx` over the whole file.
WINDOWS_RANGE_HOLDER = r'''
"""Holds a Windows byte-range lock the way the Rust binary does."""
import ctypes
import os
import sys
import time
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.LockFileEx.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
]
kernel32.LockFileEx.restype = wintypes.BOOL
kernel32.UnlockFileEx.argtypes = kernel32.LockFileEx.argtypes
kernel32.UnlockFileEx.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_ALWAYS = 4
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# OPEN_ALWAYS: the lock file may not exist yet, and the Rust binary creates
# it too. OpenFileW would fail on a missing file.
#
# The share mode is the one the Rust binary uses: `std::fs::OpenOptions`
# opens with FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE. A share
# mode of zero would deny the other side the *open* itself, so the Python
# port would fail to open the file and report a broken lock instead of a
# busy surface — the exclusion has to come from the range lock, not from
# the open.
handle = kernel32.CreateFileW(
    sys.argv[1],
    GENERIC_READ | GENERIC_WRITE,
    FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
    None,
    OPEN_ALWAYS,
    FILE_ATTRIBUTE_NORMAL,
    None,
)
if handle is None or handle == INVALID_HANDLE_VALUE:
    raise SystemExit(f"could not open the lock file: {ctypes.get_last_error()}")
overlapped = ctypes.create_string_buffer(32)
if not kernel32.LockFileEx(
    handle, LOCKFILE_EXCLUSIVE_LOCK, 0, 0xFFFFFFFF, 0xFFFFFFFF, overlapped
):
    raise SystemExit(f"could not take the range lock: {ctypes.get_last_error()}")
with open(sys.argv[2], "w") as marker:
    marker.write(str(os.getpid()))
while not os.path.exists(sys.argv[3]):
    time.sleep(0.02)
kernel32.UnlockFileEx(handle, 0, 0xFFFFFFFF, 0xFFFFFFFF, overlapped)
kernel32.CloseHandle(handle)
'''

#: A one-liner that tries to take the Windows range lock and says what
#: happened.
WINDOWS_RANGE_PROBE = r"""
import ctypes
import sys
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.argtypes = [
    wintypes.LPCWSTR,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.HANDLE,
]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.LockFileEx.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.DWORD,
    wintypes.LPVOID,
]
kernel32.LockFileEx.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

# The same share mode as the Rust binary: the open is shared, and the
# exclusion comes from the range lock.
handle = kernel32.CreateFileW(
    sys.argv[1],
    0x80000000 | 0x40000000,
    0x00000001 | 0x00000002 | 0x00000004,
    None,
    4,
    0x80,
    None,
)
if handle is None or handle == INVALID_HANDLE_VALUE:
    raise SystemExit(f"could not open the lock file: {ctypes.get_last_error()}")
overlapped = ctypes.create_string_buffer(32)
if kernel32.LockFileEx(handle, 0x00000002, 0, 0xFFFFFFFF, 0xFFFFFFFF, overlapped):
    print("free")
else:
    print(f"blocked: {ctypes.get_last_error()}")
kernel32.CloseHandle(handle)
"""

#: A one-liner that tries to take a POSIX `flock` or a POSIX record lock.
POSIX_PROBE = r"""
import fcntl
import os
import sys

fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)
try:
    if sys.argv[2] == "flock":
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("blocked")
else:
    print("free")
"""


def _run[T](coro: Coroutine[Any, Any, T], seconds: float = 30) -> T:
    """Run a coroutine under an outer timeout, so a regression cannot hang CI."""
    return asyncio.run(asyncio.wait_for(coro, seconds))


def _take(lock: SurfaceLock) -> None:
    """Take the lock and give it straight back."""
    _run(lock.acquire())
    lock.release()


def _wait_for_count(directory: Path, count: int, seconds: float = 20) -> None:
    """Wait until the directory holds `count` files. The wait is bounded."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if directory.is_dir() and len(list(directory.iterdir())) >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"{directory} never held {count} files")


def _wait_for_lines(path: Path, count: int, seconds: float = 20) -> None:
    """Wait until the log holds `count` lines. The wait is bounded."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and len(path.read_text().splitlines()) >= count:
            return
        time.sleep(0.02)
    raise AssertionError(f"{path} never held {count} lines")


def _start_holder(
    spawn: Callable[..., subprocess.Popen[Any]],
    tmp_path: Path,
    lock_path: Path,
) -> tuple[subprocess.Popen[bytes], Path, Path]:
    """Start a fake holder and wait until it holds the lock."""
    script = tmp_path / "holder.py"
    script.write_text(HOLDER)
    held = tmp_path / "held"
    release = tmp_path / "release"
    process = spawn(
        [sys.executable, str(script), str(lock_path), str(held), str(release)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if held.exists():
                return process, held, release
            if process.poll() is not None:
                error = process.stderr.read().decode(errors="replace") if process.stderr else ""
                raise AssertionError(f"the holder died before it held the lock: {error}")
            time.sleep(0.02)
        raise AssertionError("the holder never took the lock")
    except BaseException:
        # The holder is ours: a failed startup must not leave it running.
        process.kill()
        process.wait(timeout=20)
        raise


def _start_sessions(
    spawn: Callable[..., subprocess.Popen[Any]],
    tmp_path: Path,
    lock_path: Path,
) -> tuple[list[subprocess.Popen[bytes]], Path, Path, Path, Path]:
    """Start the two fake sessions and wait until both are ready.

    A session that dies on the way up is our failure, not a timeout: the
    test says so instead of waiting for a marker that will never come.
    """
    script = tmp_path / "session.py"
    script.write_text(SESSION)
    log = tmp_path / "log"
    ready = tmp_path / "ready"
    go = tmp_path / "go"
    release = tmp_path / "release"
    contended = tmp_path / "contended"
    processes = [
        spawn(
            [
                sys.executable,
                str(script),
                str(lock_path),
                str(log),
                str(ready),
                str(go),
                str(release),
                str(contended),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        for _ in range(2)
    ]
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if ready.is_dir() and len(list(ready.iterdir())) >= 2:
                return processes, log, go, release, contended
            for process in processes:
                if process.poll() is not None:
                    error = process.stderr.read().decode(errors="replace") if process.stderr else ""
                    raise AssertionError(f"a session died before it was ready: {error}")
            time.sleep(0.02)
        raise AssertionError("the sessions never became ready")
    except BaseException:
        # The sessions are ours: a failed startup must not leave them running.
        for process in processes:
            process.kill()
            process.wait(timeout=20)
        raise


def test_the_lock_is_free_again_after_the_holder_exits_normally(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A holder that lets go leaves the lock free for the next one."""
    lock_path = tmp_path / "surface.lock"
    process, _held, release = _start_holder(child, tmp_path, lock_path)
    try:
        with pytest.raises(AppError) as caught:
            _run(SurfaceLock(lock_path, wait_limit=0.5).acquire())
        assert caught.value.kind is ErrorKind.busy

        release.write_text("go")
        process.wait(timeout=20)

        _take(SurfaceLock(lock_path, wait_limit=5))
    finally:
        process.kill()
        process.wait(timeout=20)


def test_the_os_releases_the_lock_when_the_holder_is_killed(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A holder that dies leaves no stale lock: the OS does the releasing."""
    lock_path = tmp_path / "surface.lock"
    process, _held, _release = _start_holder(child, tmp_path, lock_path)
    try:
        process.kill()
        process.wait(timeout=20)

        _take(SurfaceLock(lock_path, wait_limit=5))
    finally:
        process.kill()
        process.wait(timeout=20)


def test_a_contended_lock_gives_up_with_busy(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A queued run waits for a bounded time and then says the surface is busy."""
    lock_path = tmp_path / "surface.lock"
    process, _held, _release = _start_holder(child, tmp_path, lock_path)
    try:
        started = time.monotonic()
        with pytest.raises(AppError) as caught:
            _run(SurfaceLock(lock_path, wait_limit=1.0).acquire())
        elapsed = time.monotonic() - started

        assert caught.value.kind is ErrorKind.busy
        assert elapsed < 10
        # The waiter names the holder it is waiting for.
        assert "chatgpt-use" in caught.value.message
    finally:
        process.kill()
        process.wait(timeout=20)


def test_the_busy_policy_fails_at_once_and_never_waits(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """`--busy fail` does not queue: it says the surface is busy and stops.

    The wait limit is long on purpose: a caller that waited even a moment
    would fail this test, and the whole point of the policy is that it does
    not wait.
    """
    lock_path = tmp_path / "surface.lock"
    process, _held, _release = _start_holder(child, tmp_path, lock_path)
    try:
        started = time.monotonic()
        with pytest.raises(AppError) as caught:
            _run(SurfaceLock(lock_path, busy_fail=True, wait_limit=60).acquire())
        elapsed = time.monotonic() - started

        assert caught.value.kind is ErrorKind.busy
        assert elapsed < 5
        assert "--busy fail" in caught.value.message
    finally:
        process.kill()
        process.wait(timeout=20)


def test_the_lock_is_released_when_the_run_it_guards_raises(tmp_path: Path) -> None:
    """An exception inside the guarded run gives the lock back.

    A lock that stayed taken would block every later run until the process
    died — the surface would be busy for a reason nobody could see.
    """
    lock_path = tmp_path / "surface.lock"

    async def scenario() -> None:
        async with SurfaceLock(lock_path, wait_limit=5):
            raise RuntimeError("the run failed")

    with pytest.raises(RuntimeError):
        _run(scenario())

    # The lock is free again: the next run takes it.
    _take(SurfaceLock(lock_path, wait_limit=5))


def test_a_queued_caller_that_is_cancelled_stops_waiting(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A cancel request reaches a run that is still queued."""
    lock_path = tmp_path / "surface.lock"
    process, _held, _release = _start_holder(child, tmp_path, lock_path)
    marker = tmp_path / "cancel"
    try:

        async def scenario() -> AppError:
            polled = asyncio.Event()

            def cancelled() -> bool:
                # The waiter polls this inside the contention loop only, so
                # the event means it is really waiting for the lock.
                polled.set()
                return marker.exists()

            task = asyncio.create_task(
                SurfaceLock(lock_path, wait_limit=60, cancelled=cancelled).acquire()
            )
            await asyncio.wait_for(polled.wait(), timeout=20)
            marker.write_text("cancel")
            with pytest.raises(AppError) as caught:
                await task
            return caught.value

        caught = _run(scenario())
        assert caught.kind is ErrorKind.cancelled
        # The waiter did not take the lock; the holder still holds it.
        with pytest.raises(AppError) as busy:
            _run(SurfaceLock(lock_path, wait_limit=0.5).acquire())
        assert busy.value.kind is ErrorKind.busy
    finally:
        process.kill()
        process.wait(timeout=20)


def test_a_queued_caller_that_is_cancelled_as_a_task_stops_waiting(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """Cancelling the waiting task stops the wait and leaves the lock alone."""
    lock_path = tmp_path / "surface.lock"
    process, _held, _release = _start_holder(child, tmp_path, lock_path)
    try:

        async def scenario() -> None:
            polled = asyncio.Event()

            def cancelled() -> bool:
                # See above: this is only polled inside the contention loop.
                polled.set()
                return False

            task = asyncio.create_task(
                SurfaceLock(lock_path, wait_limit=60, cancelled=cancelled).acquire()
            )
            await asyncio.wait_for(polled.wait(), timeout=20)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        _run(scenario())

        with pytest.raises(AppError) as busy:
            _run(SurfaceLock(lock_path, wait_limit=0.5).acquire())
        assert busy.value.kind is ErrorKind.busy
    finally:
        process.kill()
        process.wait(timeout=20)


def test_a_lock_that_cannot_be_opened_fails_closed(tmp_path: Path) -> None:
    """A run that cannot take the lock must not touch the browser.

    The lock is the only thing that keeps two runs off the shared ChatGPT
    surface, so a lock file we cannot open is an error, not a warning: the
    alternative is two runs driving one account at the same time.
    """
    lock_path = tmp_path / "surface.lock"
    # A directory cannot be opened as a lock file.
    lock_path.mkdir()

    with pytest.raises(AppError) as caught:
        _run(SurfaceLock(lock_path, wait_limit=1.0).acquire())

    assert caught.value.kind is ErrorKind.error
    assert "surface lock" in caught.value.message


def test_a_lock_that_cannot_be_taken_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock error that is not contention is a failure, not a busy surface.

    Reporting "busy" for a broken lock would send the caller round the loop
    again and again; the browser must not be touched on a lock we do not hold.
    """
    lock_path = tmp_path / "surface.lock"

    def broken(_fd: int) -> bool:
        raise OSError(errno.EIO, "the filesystem does not lock")

    monkeypatch.setattr(surface_lock, "_try_lock", broken)

    with pytest.raises(AppError) as caught:
        _run(SurfaceLock(lock_path, wait_limit=1.0).acquire())

    assert caught.value.kind is ErrorKind.error
    assert "surface lock" in caught.value.message


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc")
def test_a_cancelled_waiter_does_not_leak_its_descriptor(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """A waiter that is cancelled gives its descriptor back."""
    lock_path = tmp_path / "surface.lock"
    process, _held, _release = _start_holder(child, tmp_path, lock_path)

    async def scenario() -> None:
        polled = asyncio.Event()

        def cancelled() -> bool:
            # The callback is polled only inside the contention loop, so the
            # event means the descriptor is open and the lock was tried.
            polled.set()
            return False

        task = asyncio.create_task(
            SurfaceLock(lock_path, wait_limit=60, cancelled=cancelled).acquire()
        )
        await asyncio.wait_for(polled.wait(), timeout=20)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        before = len(os.listdir("/proc/self/fd"))
        for _ in range(5):
            _run(scenario())
        after = len(os.listdir("/proc/self/fd"))
        # One descriptor per cancelled waiter would be five more.
        assert after - before <= 1, f"{after - before} descriptors leaked"
    finally:
        process.kill()
        process.wait(timeout=20)


def test_two_sessions_serialize_globally(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """Two sessions driving the surface take turns, never both at once.

    The two sessions are released together and the first one holds the
    surface until the test lets go. The other one says when it has been
    blocked, so the test knows it really tried to get in: without that, a
    session that was simply not scheduled yet would let a broken
    implementation pass.
    """
    lock_path = tmp_path / "surface.lock"
    processes, log, go, release, contended = _start_sessions(child, tmp_path, lock_path)
    try:
        go.write_text("go")
        # One of them is on the surface; the other one is waiting for it.
        _wait_for_lines(log, 1)
        _wait_for_count(contended, 1)
        assert len(log.read_text().splitlines()) == 1, "two sessions were on the surface at once"
        # Let go: the second one gets in only after the first one is out.
        release.write_text("go")
        for process in processes:
            process.wait(timeout=30)
        lines = log.read_text().splitlines()
    finally:
        for process in processes:
            process.kill()
            process.wait(timeout=20)

    assert len(lines) == 4
    # start, end, start, end — never two starts in a row.
    assert [line.split()[0] for line in lines] == ["start", "end", "start", "end"]
    assert lines[0].split()[1] == lines[1].split()[1]
    assert lines[2].split()[1] == lines[3].split()[1]


def test_a_wait_limit_that_is_not_a_number_of_seconds_is_refused(tmp_path: Path) -> None:
    """A wait that never ends is a mistake, and it is refused.

    `inf` would queue forever and `nan` compares false against everything:
    both would turn the wait off without saying so.
    """
    lock_path = tmp_path / "surface.lock"

    for wait_limit in (float("inf"), float("nan"), -float("inf")):
        with pytest.raises(ValueError):
            SurfaceLock(lock_path, wait_limit=wait_limit)


def test_a_deadlock_is_not_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lock that fails with a deadlock is broken, not busy.

    Only the errors a lock reports for "somebody else holds it" are
    contention; anything else is a failure of the lock itself, and the
    browser must not be touched on it.
    """
    lock_path = tmp_path / "surface.lock"

    def deadlocked(_fd: int) -> bool:
        raise OSError(errno.EDEADLK, "the lock is in a deadlock")

    monkeypatch.setattr(surface_lock, "_try_lock", deadlocked)

    with pytest.raises(AppError) as caught:
        _run(SurfaceLock(lock_path, wait_limit=1.0).acquire())

    assert caught.value.kind is ErrorKind.error
    assert "surface lock" in caught.value.message


def test_the_lock_file_is_never_deleted(tmp_path: Path) -> None:
    """The file stays: the OS releases the lock, nobody unlinks it."""
    lock_path = tmp_path / "surface.lock"
    _take(SurfaceLock(lock_path, wait_limit=5))

    assert lock_path.exists()
    # And it is still usable.
    _take(SurfaceLock(lock_path, wait_limit=5))


def test_the_holder_line_names_the_holder(tmp_path: Path) -> None:
    """The lock file says who holds it, so a waiter can say it out loud."""
    lock_path = tmp_path / "surface.lock"
    _run(SurfaceLock(lock_path, wait_limit=5).acquire())

    assert holder_label(lock_path.read_text()) == f"chatgpt-use (pid {os.getpid()})"


def test_the_holder_label_degrades_instead_of_failing() -> None:
    """A lock file nobody stamped still produces a usable phrase."""
    assert holder_label("") == "another chatgpt turn"
    assert holder_label("\n") == "another chatgpt turn"
    assert holder_label("chatgpt-imagegen 42\nchatgpt-use 43\n") == "chatgpt-imagegen (pid 42)"
    assert holder_label("somebody") == "somebody"


@pytest.mark.skipif(os.name == "nt", reason="POSIX record locks are not flock")
def test_the_lock_is_a_flock_and_not_a_posix_record_lock(tmp_path: Path) -> None:
    """`flock` and `fcntl.lockf` do not exclude each other: we use `flock`.

    The Rust binary locks with `std::fs::File::try_lock`, which is `flock`
    on POSIX. A `lockf` would look right in a single-implementation test and
    be invisible to the Rust binary, so the primitive is checked here.
    """
    lock_path = tmp_path / "surface.lock"
    _run(SurfaceLock(lock_path, wait_limit=5).acquire())

    flock = subprocess.run(
        [sys.executable, "-c", POSIX_PROBE, str(lock_path), "flock"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    lockf = subprocess.run(
        [sys.executable, "-c", POSIX_PROBE, str(lock_path), "lockf"],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert flock.stdout.strip() == "blocked", "a flock must not get in"
    assert lockf.stdout.strip() == "free", "lockf is a different lock"


@pytest.mark.skipif(os.name != "nt", reason="Windows byte-range locks")
def test_the_lock_excludes_the_windows_range_lock(
    tmp_path: Path,
    child: Callable[..., subprocess.Popen[Any]],
    wait_for_file: Callable[..., None],
) -> None:
    """`msvcrt.locking` and `LockFileEx` are the same byte-range lock.

    The Rust binary locks with `LockFileEx` over the whole file; our lock
    takes byte 0 of it. The two have to exclude each other, or the Python
    port and the Rust binary would drive the surface at the same time.
    """
    lock_path = tmp_path / "surface.lock"
    holder = tmp_path / "range_holder.py"
    holder.write_text(WINDOWS_RANGE_HOLDER)
    held = tmp_path / "held"
    release = tmp_path / "release"
    process = child(
        [sys.executable, str(holder), str(lock_path), str(held), str(release)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for_file(held)
        # The Rust-style lock holds the file: we must not get in.
        with pytest.raises(AppError) as caught:
            _run(SurfaceLock(lock_path, wait_limit=0.5).acquire())
        assert caught.value.kind is ErrorKind.busy

        release.write_text("go")
        process.wait(timeout=20)

        # And the other way round: our lock keeps the Rust-style one out.
        _run(SurfaceLock(lock_path, wait_limit=5).acquire())
        probe = subprocess.run(
            [sys.executable, "-c", WINDOWS_RANGE_PROBE, str(lock_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert probe.stdout.strip().startswith("blocked"), probe.stdout
    finally:
        process.kill()
        process.wait(timeout=20)
