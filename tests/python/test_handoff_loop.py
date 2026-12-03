"""The handoff runner must not block the event loop (review R1-4)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import anyio

from chatgpt_use.adapters.process.runner import SubprocessRunner
from chatgpt_use.application import workflows
from chatgpt_use.application.ports import ProcessOutcome


class _SlowRunner:
    """A runner that takes a while, like a real `codex exec`."""

    def __init__(self, delay: float) -> None:
        self.delay = delay
        self.runs: list[tuple[list[str], Path]] = []

    def run(self, argv: Any, *, cwd: Path, timeout: float | None = None) -> ProcessOutcome:
        del timeout
        self.runs.append((list(argv), cwd))
        time.sleep(self.delay)
        return ProcessOutcome(returncode=0)


CONTRACT = json.loads(
    (Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json").read_text(
        encoding="utf-8"
    )
)


def _packet(tmp_path: Path) -> Path:
    """The contract's own packet shape, so the fixture cannot drift."""
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(CONTRACT["delegation"]["packet"]), encoding="utf-8")
    return path


class _Request:
    def __init__(self, packet: Path, cwd: Path) -> None:
        self.packet = str(packet)
        self.cwd = str(cwd)
        self.execute = True
        self.to = __import__("chatgpt_use.domain.enums", fromlist=["Executor"]).Executor.codex


def test_a_slow_handoff_does_not_freeze_the_event_loop(tmp_path: Path) -> None:
    """The heartbeat must keep ticking while the executor runs.

    `run_handoff` is async and called a synchronous runner directly, so every
    other task — including the cancel watcher for that very child — was
    frozen for the whole run. A heartbeat proves the loop is still live.
    """
    runner = _SlowRunner(delay=0.6)
    request = _Request(_packet(tmp_path), tmp_path)
    beats: list[int] = []

    async def heartbeat() -> None:
        while True:
            beats.append(1)
            await anyio.sleep(0.05)

    async def scenario() -> Any:
        async with anyio.create_task_group() as group:
            group.start_soon(heartbeat)
            outcome = await workflows.run_handoff(request, runner=runner, say=lambda _line: None)
            group.cancel_scope.cancel()
            return outcome

    outcome = anyio.run(scenario)
    assert outcome.status.value == "completed"
    assert len(beats) > 3, f"the loop was blocked (only {len(beats)} beats)"


def test_the_runner_keeps_the_bounded_guarantees(tmp_path: Path) -> None:
    """R2-12: it is a thin configuration of the shared runner, not a third one."""
    runner = SubprocessRunner(default_timeout=10)
    outcome = runner.run(["sh", "-c", "printf hello; printf err >&2"], cwd=tmp_path)
    assert outcome.returncode == 0


def test_a_missing_executor_is_reported_not_raised(tmp_path: Path) -> None:
    runner = SubprocessRunner(default_timeout=5)
    outcome = runner.run(["definitely-not-a-real-binary-xyz"], cwd=tmp_path)
    assert outcome.missing is True
    assert outcome.returncode == -1


def test_the_runner_honours_its_deadline(tmp_path: Path) -> None:
    """A hung executor must not hold the command forever."""
    runner = SubprocessRunner(default_timeout=0.3)
    started = time.monotonic()
    outcome = runner.run(["sh", "-c", "sleep 30"], cwd=tmp_path)
    elapsed = time.monotonic() - started
    assert outcome.returncode != 0
    assert elapsed < 5, f"the deadline did not fire ({elapsed:.1f}s)"
