"""The seventh (chatgpt-use) review round: process lifecycle, cancellation, budgets."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.process.output import DRAIN_GRACE, End, wait_bounded
from chatgpt_use.adapters.tools import skills
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode

# -- P1.2: the shell must not wait for an EOF a grandchild never sends -------


def test_a_grandchild_holding_the_pipe_does_not_hang_the_shell(tmp_path: Path) -> None:
    """`_collect` used to end in an unbounded `out.join()`.

    The shell exits, a grandchild inherits stdout and keeps it open, and the
    join waits for an EOF that never comes — with the deadline already passed.
    Review P1.2. The shell now waits through the shared `wait_bounded`.
    """
    from chatgpt_use.adapters.tools.shell import run_oneshot

    started = time.monotonic()
    result = run_oneshot(
        "sleep 20 & printf started; exit 0",
        cwd=tmp_path,
        mode=PermissionMode.safe,
        timeout=10,
    )
    elapsed = time.monotonic() - started
    assert elapsed < DRAIN_GRACE + 10, f"the shell waited {elapsed:.1f}s"
    assert "started" in result.stdout


def test_wait_bounded_reports_the_cap_and_not_a_full_result() -> None:
    import subprocess

    proc = subprocess.Popen(
        ["sh", "-c", "head -c 5000 /dev/zero | tr '\\0' x"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    waited = wait_bounded(proc, timeout=10, cap=100)
    assert waited.end in (End.capped, End.exited)
    assert len(waited.stdout.encode()) <= 100


# -- P1.3: a cancelled remote call stops the child -------------------------


def test_a_cancelled_execute_kills_the_shell_child(tmp_path: Path) -> None:
    """The flag a remote MCP call supplies must reach the shell (review P1.3).

    A thread cannot be killed from outside, so the executor polls this and
    kills its own process group. Proven against a real child, by pid.
    """
    executor = ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.dangerous,
        auto_approve=True,
        shell_timeout=60,
    )
    flag = threading.Event()
    pid_file = tmp_path / "child.pid"
    command = f"sh -c 'echo $$ > {pid_file}; sleep 30'"
    results: list[Any] = []

    def run() -> None:
        results.append(executor.execute("bash", {"command": command}, cancelled=flag))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pid_file.exists(), "the child never started"
    pid = int(pid_file.read_text(encoding="utf-8").strip())

    flag.set()
    thread.join(timeout=15)
    assert not thread.is_alive(), "the executor did not return after the cancel"
    assert results and "cancel" in results[0].content.lower()

    gone = time.monotonic() + 10
    while os.path.exists(f"/proc/{pid}") and time.monotonic() < gone:
        time.sleep(0.05)
    assert not os.path.exists(f"/proc/{pid}"), f"pid {pid} survived the cancel"


def test_a_cancelled_call_does_not_disturb_another_call(tmp_path: Path) -> None:
    """The flag is per CALL, not a field on the shared executor."""
    executor = ToolExecutor(cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True)
    cancelled = threading.Event()
    cancelled.set()
    executor.execute("bash", {"command": "echo hi"}, cancelled=cancelled)
    second = executor.execute("bash", {"command": "echo hi"})
    assert second.ok is True
    assert "hi" in second.content


# -- P2.2: list_skills bounds what it WALKS, not only what it finds ---------


def test_a_root_full_of_plain_files_still_stops_at_the_visit_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`SKILL_MAX_FILES` counted directories FOUND; the cost is entries VISITED."""
    root = tmp_path / "skills"
    root.mkdir()
    for index in range(200):
        (root / f"f{index}.txt").touch()
    monkeypatch.setattr(skills, "SKILL_MAX_VISITED", 25)
    listing = skills.list_skills(skills.SkillRoots(path=root))
    assert "PARTIAL" in listing
    assert "25" in listing
