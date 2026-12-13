"""Behavioural tests for the Shell adapter's process-kit integration."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from chatgpt_use.adapters.tools import shell as shell_tool
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode


def _file_state(path: Path) -> str:
    """What a file the descendant writes holds, for a diagnostic."""
    if not path.exists():
        return "missing"
    size = path.stat().st_size
    return "empty" if size == 0 else f"{size} bytes"


def _ready(pid_file: Path, beat: Path, *, timeout: float = 20.0) -> int:
    """Wait until the descendant says it is ready: its pid and its first beat.

    A descendant writes its pid and its heartbeat one after the other, so a
    file that is not there yet is a descendant that is still STARTING, not
    a failed test: the wait is bounded and a missing file is simply not
    ready yet. The answer on failure names what was seen.
    """
    deadline = time.monotonic() + timeout
    pid = 0
    while time.monotonic() < deadline:
        text = pid_file.read_text().strip() if pid_file.exists() else ""
        pid = int(text) if text.isdigit() else 0
        size = beat.stat().st_size if beat.exists() else 0
        if pid and size > 0:
            return pid
        time.sleep(0.01)
    raise AssertionError(
        f"the descendant never started: the pid is {pid or 'unknown'}, "
        f"the pid file is {_file_state(pid_file)}, "
        f"the heartbeat file is {_file_state(beat)}"
    )


def test_normal_exit_and_streams(tmp_path: Path) -> None:
    result = shell_tool.run_oneshot(
        "printf out; printf err >&2; exit 7",
        cwd=tmp_path,
        mode=PermissionMode.safe,
    )
    assert result.stdout == "out"
    assert result.stderr == "err"
    assert result.exit_code == 7


def test_stdin_is_inherited(tmp_path: Path) -> None:
    """The shell reads the caller's stdin, in a process of its own.

    The check replaces the descriptor 0 of the PROCESS, so it runs in a
    subprocess of its own: a stdin swapped under the test session would be
    global state, and the rest of the suite would inherit it.
    """
    probe = tmp_path / "probe.py"
    probe.write_text(
        f"""import os, sys
from chatgpt_use.adapters.tools import shell as shell_tool
from chatgpt_use.domain.enums import PermissionMode

read_fd, write_fd = os.pipe()
os.write(write_fd, b"hello\\n")
os.close(write_fd)
saved = os.dup(0)
try:
    os.dup2(read_fd, 0)
finally:
    os.close(read_fd)
try:
    result = shell_tool.run_oneshot(
        "read line; printf '%s' \\"$line\\"",
        cwd={str(tmp_path)!r},
        mode=PermissionMode.safe,
        timeout=10,
    )
finally:
    os.dup2(saved, 0)
    os.close(saved)
sys.stdout.write("RESULT:" + result.stdout)
""",
        encoding="utf-8",
    )
    finished = subprocess.run(
        [sys.executable, str(probe)],
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert "RESULT:hello" in finished.stdout, finished.stdout


def test_filtered_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CGU_TEST_TOKEN", "leaked")
    result = shell_tool.run_oneshot("env", cwd=tmp_path, mode=PermissionMode.safe)
    assert "leaked" not in result.stdout
    assert "leaked" not in result.stderr


def test_byte_cap_boundary(tmp_path: Path) -> None:
    command = (
        f"{sys.executable} -c 'import sys; sys.stdout.write(\"x\" * {shell_tool.BASH_OUTPUT_CAP})'"
    )
    result = shell_tool.run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe)
    assert len(result.stdout) == shell_tool.BASH_OUTPUT_CAP
    assert result.truncated is False

    over = shell_tool.BASH_OUTPUT_CAP + 1
    command2 = f"{sys.executable} -c 'import sys; sys.stdout.write(\"x\" * {over})'"
    result2 = shell_tool.run_oneshot(command2, cwd=tmp_path, mode=PermissionMode.safe)
    assert len(result2.stdout) == shell_tool.BASH_OUTPUT_CAP
    assert result2.truncated is True


def test_independent_stdout_stderr_caps(tmp_path: Path) -> None:
    over = shell_tool.BASH_OUTPUT_CAP + 5
    stdout_result = shell_tool.run_oneshot(
        f"{sys.executable} -c 'import sys; sys.stdout.write(\"a\" * {over})'",
        cwd=tmp_path,
        mode=PermissionMode.safe,
    )
    stderr_result = shell_tool.run_oneshot(
        f"{sys.executable} -c 'import sys; sys.stderr.write(\"b\" * {over})'",
        cwd=tmp_path,
        mode=PermissionMode.safe,
    )
    assert len(stdout_result.stdout) == shell_tool.BASH_OUTPUT_CAP
    assert stdout_result.truncated is True
    assert len(stderr_result.stderr) == shell_tool.BASH_OUTPUT_CAP
    assert stderr_result.truncated is True


def test_unicode_cap_is_bytes(tmp_path: Path) -> None:
    count = shell_tool.BASH_OUTPUT_CAP // 4
    command = f"{sys.executable} -c 'import sys; sys.stdout.write(\"\\U0001f600\" * {count + 1})'"
    result = shell_tool.run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe)
    assert len(result.stdout.encode("utf-8")) == shell_tool.BASH_OUTPUT_CAP
    assert result.truncated is True


def test_timeout(tmp_path: Path) -> None:
    result = shell_tool.run_oneshot("sleep 30", cwd=tmp_path, mode=PermissionMode.safe, timeout=1)
    assert result.timed_out is True
    assert result.exit_code is None
    assert result.cancelled is False


def test_unlimited_timeout(tmp_path: Path) -> None:
    result = shell_tool.run_oneshot(
        "sleep 0.1; echo done", cwd=tmp_path, mode=PermissionMode.safe, timeout=0
    )
    assert result.exit_code == 0
    assert "done" in result.stdout


def test_held_pipe(tmp_path: Path, stopped_process: Callable[..., tuple[bool, str]]) -> None:
    """A descendant that holds the pipe is a partial capture, and it is stopped.

    The descendant says when it is ready, so the shell does not exit before
    the pipe is held by a process that is certainly running. The READINESS
    is a handshake and not a guess: the descendant opens its heartbeat
    file, writes to it, and only THEN writes the pid file the shell waits
    for. So a pid file that exists means the heartbeat file exists and has
    content - the test never has to ask about a file that may not be there.

    The proof that it was STOPPED is the PROCESS: a pid the kernel still
    knows is a process that is still there. The heartbeat is the second
    witness - a process that is gone cannot write any more - but it is not
    the judge on its own: a heartbeat that pauses for a moment is a live
    process that the operating system descheduled, not a process that
    stopped.
    """
    pid_file = tmp_path / "pid"
    beat_file = tmp_path / "beat"
    script = tmp_path / "hold.py"
    script.write_text(
        "import os, time\n"
        f"beat = open({str(beat_file)!r}, 'a')\n"
        "beat.write('x')\n"
        "beat.flush()\n"
        "os.write(1, b'x')\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "while True:\n"
        "    beat.write('x')\n"
        "    beat.flush()\n"
        "    time.sleep(0.02)\n"
    )
    # The shell waits for the descendant to be ready: the pipe is held by a
    # process that is certainly running when the shell exits.
    command = f"{sys.executable} {script} & while [ ! -s {pid_file} ]; do sleep 0.01; done; exit 0"
    result = shell_tool.run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe, timeout=20)
    pid = 0
    try:
        assert result.pipe_held is True
        assert result.stdout == "x"
        # The handshake: the descendant wrote its pid and its heartbeat, so
        # the pipe is held by a process that is certainly running.
        pid = _ready(pid_file, beat_file)
        # The descendant was stopped: the kernel does not know it any more,
        # and its heartbeat has stopped growing.
        stopped, diagnostics = stopped_process(pid, beat=beat_file)
        assert stopped, f"the descendant is still working: {diagnostics}"
    finally:
        # The test cleans up after itself, so a defect does not leave a
        # process behind. The assertions above are what judge the library:
        # this only makes sure the machine is clean afterwards.
        if pid:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.kill(pid, signal.SIGKILL)


def test_persistent_round_trip(tmp_path: Path) -> None:
    state = tmp_path / "state"
    ex = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        state_dir=state,
        bash_timeout=30,
    )
    try:
        assert "sub" in ex.execute("bash", {"command": "mkdir -p sub && cd sub && pwd"}).content
        assert "sub" in ex.execute("bash", {"command": "pwd"}).content
        ex.execute("bash", {"command": "export CGU_MARK=hello"})
        assert "hello" in ex.execute("bash", {"command": "echo $CGU_MARK"}).content
    finally:
        ex.close()


def test_concurrent_one_shot_results_independent(tmp_path: Path) -> None:
    barrier = threading.Barrier(2, timeout=30)
    results: dict[str, shell_tool.ShellResult] = {}
    failures: list[BaseException] = []

    def worker(marker: str) -> None:
        try:
            barrier.wait()
            results[marker] = shell_tool.run_oneshot(
                f"printf {marker}", cwd=tmp_path, mode=PermissionMode.safe, timeout=30
            )
        except BaseException as exc:  # the failure belongs to the test thread
            failures.append(exc)

    threads = [
        threading.Thread(target=worker, args=(marker,), daemon=True) for marker in ("a", "b")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    for thread in threads:
        assert not thread.is_alive(), "a shell call did not finish"
    assert not failures, f"a shell call raised: {failures[0]!r}"
    assert len(results) == 2, "both calls have to answer"
    assert {result.stdout for result in results.values()} == {"a", "b"}
    assert all(result.exit_code == 0 for result in results.values())
