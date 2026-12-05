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

    def run(
        self,
        argv: Any,
        *,
        cwd: Path,
        timeout: float | None = None,
        cancelled: Any = None,
    ) -> ProcessOutcome:
        del timeout, cancelled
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


# -- fifth review: the executor's report must reach the caller (P1-1) --------
#
# `codex exec` reports its result on stdout. Dropping it left the caller with
# a success line and nothing the agent said, and with an exit code and no
# stderr when it failed.


class _ReportingRunner:
    """A runner whose child prints a report, like a real executor."""

    def __init__(
        self, *, returncode: int = 0, stdout: str = "", stderr: str = "", end: str = "exited"
    ) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.end = end

    def run(
        self,
        argv: Any,
        *,
        cwd: Path,
        timeout: float | None = None,
        cancelled: Any = None,
    ) -> ProcessOutcome:
        del argv, cwd, timeout, cancelled
        return ProcessOutcome(
            returncode=self.returncode,
            stdout=self.stdout,
            stderr=self.stderr,
            end=self.end,
        )


def _handoff(tmp_path: Path, runner: Any) -> Any:
    return anyio.run(
        lambda: workflows.run_handoff(
            _Request(_packet(tmp_path), tmp_path), runner=runner, say=lambda _line: None
        )
    )


def test_a_successful_handoff_shows_what_the_executor_reported(tmp_path: Path) -> None:
    """Exit 0 is not "the task is done"; the report is how the caller judges."""
    outcome = _handoff(
        tmp_path,
        _ReportingRunner(stdout="Changed src/a.py to return 42. Tests pass."),
    )
    assert outcome.status.value == "completed"
    assert "Changed src/a.py to return 42" in outcome.text
    assert "status 0" in outcome.text


def test_a_failed_handoff_keeps_the_stderr_that_explains_it(tmp_path: Path) -> None:
    outcome = _handoff(
        tmp_path,
        _ReportingRunner(returncode=2, stderr="error: unknown model `x`"),
    )
    assert outcome.status.value == "failed"
    assert "unknown model" in outcome.error.message
    assert "NOT confirmed done" in outcome.error.message


def test_a_deadline_is_reported_as_a_deadline_not_an_exit_code(tmp_path: Path) -> None:
    """The exit status is ours in that case, so naming it would mislead."""
    outcome = _handoff(tmp_path, _ReportingRunner(returncode=-9, end="timed_out"))
    assert outcome.status.value == "failed"
    assert "deadline" in outcome.error.message
    assert "exited with status" not in outcome.error.message


def test_a_truncated_report_says_it_is_partial(tmp_path: Path) -> None:
    outcome = _handoff(
        tmp_path,
        _ReportingRunner(stdout="a lot of output", end="capped"),
    )
    assert outcome.status.value == "failed"
    assert "PARTIAL" in outcome.error.message


def test_an_executor_that_printed_nothing_says_so(tmp_path: Path) -> None:
    outcome = _handoff(tmp_path, _ReportingRunner(stdout="", stderr=""))
    assert outcome.status.value == "completed"
    assert "printed nothing" in outcome.text
