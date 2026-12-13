"""Behavioural tests for the Shell adapter's process-kit integration."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

from chatgpt_use.adapters.tools import shell as shell_tool
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode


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
    import os

    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"hello\n")
    os.close(write_fd)
    saved_stdin = os.dup(0)
    os.dup2(read_fd, 0)
    os.close(read_fd)
    try:
        result = shell_tool.run_oneshot(
            "read line; printf '%s' \"$line\"",
            cwd=tmp_path,
            mode=PermissionMode.safe,
            timeout=5,
        )
    finally:
        os.dup2(saved_stdin, 0)
        os.close(saved_stdin)
    assert result.stdout == "hello"
    assert result.exit_code == 0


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


def test_held_pipe(tmp_path: Path) -> None:
    import os
    import time

    pid_file = tmp_path / "pid"
    script = tmp_path / "hold.py"
    script.write_text(
        "import os, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "os.write(1, b'x')\n"
        "time.sleep(30)\n"
    )
    command = f"{sys.executable} {script} &\nexit 0"
    result = shell_tool.run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe, timeout=1)
    assert result.pipe_held is True
    assert result.stdout == "x"

    if pid_file.exists():
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                with open(f"/proc/{pid}/stat") as proc_file:
                    state = proc_file.read().split()[2]
            except FileNotFoundError:
                break
            if state == "Z":
                break
            time.sleep(0.01)
        try:
            with open(f"/proc/{pid}/stat") as proc_file:
                state = proc_file.read().split()[2]
        except FileNotFoundError:
            state = None
        if state not in (None, "Z"):
            with __import__("contextlib").suppress(ProcessLookupError):
                os.kill(pid, 9)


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
    barrier = threading.Barrier(2)
    results: list[shell_tool.ShellResult] = []

    def worker(marker: str) -> None:
        barrier.wait()
        results.append(
            shell_tool.run_oneshot(f"printf {marker}", cwd=tmp_path, mode=PermissionMode.safe)
        )

    threads = [threading.Thread(target=worker, args=(marker,)) for marker in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert {result.stdout for result in results} == {"a", "b"}
    assert all(result.exit_code == 0 for result in results)
