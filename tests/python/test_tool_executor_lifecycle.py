"""The lifecycle of the tool executor: the calls in flight, and the processes.

Everything here goes through the PUBLIC surface: `execute()` and `close()`.
The executor's own fields are not read, and nothing inside it is
monkeypatched: the promise being tested is the one a caller sees.

The one thing that IS substituted is the shell adapter's RESULT, and only
where the operating system has to say something a test may not make it say:
a process whose ownership was LOST is handed back by the library as a handle
that cannot be stopped any more, and a test cannot make a real child lose
its ownership. The handle is the library's own type, over a real child.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from process_kit import LeftRunning
from process_kit.result import HandleState

from chatgpt_use.adapters.tools import shell as shell_tool
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode


def _executor(tmp_path: Path, **kwargs: Any) -> ToolExecutor:
    return ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        auto_approve=True,
        **kwargs,
    )


def _child(tmp_path: Path) -> subprocess.Popen[bytes]:
    """A real child that runs until it is stopped.

    It is a real process, so the tests that say a process is still running
    are saying it about the operating system and not about a stub.
    """
    script = tmp_path / "sleeper.py"
    script.write_text("import time\nwhile True:\n    time.sleep(0.05)\n", encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _handle(child: subprocess.Popen[bytes], state: HandleState) -> LeftRunning:
    """The library's own handle for a child that is still running."""
    return LeftRunning(child, state)


def _answers_with(monkeypatch: pytest.MonkeyPatch, result: shell_tool.ShellResult) -> None:
    """The shell adapter answers with `result`, whatever the command was."""

    def fake_run_oneshot(command: str, **kwargs: Any) -> shell_tool.ShellResult:
        del command, kwargs
        return result

    monkeypatch.setattr(shell_tool, "run_oneshot", fake_run_oneshot)


def test_close_waits_for_a_call_that_is_still_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that answers while a call is running is a close that lies.

    The close is made from THIS thread, so what it answers is the answer of
    the close and not the guess of another thread: the call is still
    running, so the executor still owns whatever that call may start, and a
    close that says "nothing is left" would be a promise the executor
    cannot keep.

    The call is released by a thread of its own after a controlled wait, so
    the close is certain to be waiting when the call ends - and the ORDER of
    the two events is what is judged: a close that answered before the call
    ended would have answered first, and the order would say so.
    """
    executor = _executor(tmp_path)
    started = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def fake_run_oneshot(command: str, **kwargs: Any) -> shell_tool.ShellResult:
        del command, kwargs
        started.set()
        assert release.wait(30), "the call was never released"
        order.append("call-finished")
        return shell_tool.ShellResult(stdout="done", stderr="", exit_code=0)

    monkeypatch.setattr(shell_tool, "run_oneshot", fake_run_oneshot)
    call = threading.Thread(
        target=lambda: executor.execute("bash", {"command": "true"}), daemon=True
    )
    call.start()
    assert started.wait(30), "the call never started"

    def release_later() -> None:
        # The controlled wait: the close has had its chance to start, and
        # the call ends after it. The proof is the ORDER below, not the
        # wait itself.
        time.sleep(1.0)
        release.set()

    releaser = threading.Thread(target=release_later, daemon=True)
    releaser.start()

    # The close runs HERE, in the thread of the test.
    closed = executor.close()
    order.append("close-returned")

    call.join(60)
    releaser.join(60)
    assert not call.is_alive(), "the call did not finish"
    assert not releaser.is_alive(), "the call was never released"
    # The close answered only after the call ended, and it answered "yes":
    # there was nothing left to own.
    assert closed is True, "the close did not succeed"
    assert order == ["call-finished", "close-returned"], order


def test_a_call_after_the_close_began_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A close that has begun takes no new calls.

    The close waits for the call in flight, and that wait is BOUNDED: a
    call that does not end is a failure of the close, not a reason to hang.
    So the close gives up and says so - and the refusal of a later call is
    then certain, because the close has already begun.
    """
    executor = _executor(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def fake_run_oneshot(command: str, **kwargs: Any) -> shell_tool.ShellResult:
        del command, kwargs
        started.set()
        assert release.wait(60), "the call was never released"
        return shell_tool.ShellResult(stdout="done", stderr="", exit_code=0)

    monkeypatch.setattr(shell_tool, "run_oneshot", fake_run_oneshot)
    call = threading.Thread(
        target=lambda: executor.execute("bash", {"command": "true"}), daemon=True
    )
    call.start()
    assert started.wait(30), "the call never started"

    try:
        # The close cannot succeed while the call runs: it waits, the wait
        # is bounded, and the close reports that it could not finish.
        assert executor.close() is False
        # The close has begun, so a call now is refused.
        refused = executor.execute("bash", {"command": "true"})
        assert refused.ok is False
        assert "closed" in refused.content, refused.content
    finally:
        release.set()
        call.join(60)
    assert not call.is_alive(), "the call did not finish"


def test_a_close_while_a_call_runs_fails_and_a_later_close_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed close does not poison the executor: the next attempt works.

    The close waits for the call in flight, and the wait is bounded: a call
    that does not end is a failure of the close, not a reason to hang. The
    executor is not broken by that failure - once the call has ended, the
    next close succeeds.
    """
    executor = _executor(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def fake_run_oneshot(command: str, **kwargs: Any) -> shell_tool.ShellResult:
        del command, kwargs
        started.set()
        assert release.wait(60), "the call was never released"
        return shell_tool.ShellResult(stdout="done", stderr="", exit_code=0)

    monkeypatch.setattr(shell_tool, "run_oneshot", fake_run_oneshot)
    call = threading.Thread(
        target=lambda: executor.execute("bash", {"command": "true"}), daemon=True
    )
    call.start()
    assert started.wait(30), "the call never started"

    # The call is running, so this close cannot succeed.
    assert executor.close() is False
    release.set()
    call.join(60)
    assert not call.is_alive(), "the call did not finish"
    # The executor is not broken: the next close has nothing left to stop.
    assert executor.close() is True


def test_a_call_that_ended_with_a_process_nobody_could_stop_keeps_the_close_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that ended, but whose process is still owned, is not a close.

    The call is over and its answer says so, but the process it left behind
    is still the executor's: a close that says "nothing is left" would be
    claiming a process it has not stopped.
    """
    executor = _executor(tmp_path)
    child = _child(tmp_path)
    try:
        _answers_with(
            monkeypatch,
            shell_tool.ShellResult(
                stdout="", stderr="", left_running=_handle(child, HandleState.LOST_GROUP)
            ),
        )
        outcome = executor.execute("bash", {"command": "true"})
        assert outcome.ok is True
        assert outcome.complete is False, "the call owns a process it could not stop"
        assert "could not be stopped" in outcome.partial_reason, outcome.partial_reason
        # The call is over, and the process is still running: the close says
        # so, because the executor still owns it.
        assert child.poll() is None, "the process is not running any more"
        assert executor.close() is False
        # And it stays that way: the close is safe to repeat.
        assert executor.close() is False
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def test_a_process_that_could_not_be_stopped_keeps_the_executor_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process nobody could stop is not bypassed by the next call.

    The next call is refused rather than started beside a process the
    executor owns and cannot resolve: the ownership is not lost by the
    failure to stop it.
    """
    executor = _executor(tmp_path)
    child = _child(tmp_path)
    try:
        _answers_with(
            monkeypatch,
            shell_tool.ShellResult(
                stdout="", stderr="", left_running=_handle(child, HandleState.LOST_GROUP)
            ),
        )
        executor.execute("bash", {"command": "true"})

        # A new call does not start beside a process nobody owns.
        refused = executor.execute("bash", {"command": "true"})
        assert refused.ok is False
        assert "still running" in refused.content, refused.content

        # The executor still owns the process: the close cannot claim it.
        assert executor.close() is False
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        pytest.param(
            {"timed_out": True, "timeout": 7},
            "the command timed out after 7s",
            id="timeout",
        ),
        pytest.param(
            {"cancelled": True},
            "the command was cancelled",
            id="cancellation",
        ),
        pytest.param(
            {"pipe_held": True},
            "a descendant of the command kept the output pipe open",
            id="held-pipe",
        ),
    ],
)
def test_the_reason_of_the_call_and_the_ownership_are_both_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: dict[str, Any], expected: str
) -> None:
    """The reason the call was partial and the process it owns are two facts.

    A call that timed out, was cancelled, or lost the pipe AND left a child
    behind has two things to say. The second one must not swallow the first:
    the answer names the reason the call was partial AND the process that is
    still running, and the executor still owns that process.
    """
    executor = _executor(tmp_path)
    child = _child(tmp_path)
    try:
        _answers_with(
            monkeypatch,
            shell_tool.ShellResult(
                stdout="",
                stderr="",
                left_running=_handle(child, HandleState.LOST_GROUP),
                **result,
            ),
        )
        outcome = executor.execute("bash", {"command": "true"})
        assert outcome.complete is False
        assert expected in outcome.partial_reason, outcome.partial_reason
        assert "could not be stopped" in outcome.partial_reason, outcome.partial_reason
        # The process is still running, and the executor still owns it.
        assert child.poll() is None, "the process is not running any more"
        assert executor.close() is False
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def test_a_stopped_process_is_not_held_by_the_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process the library stopped is not the executor's any more."""
    executor = _executor(tmp_path)
    child = _child(tmp_path)
    try:
        _answers_with(
            monkeypatch,
            shell_tool.ShellResult(
                stdout="", stderr="", left_running=_handle(child, HandleState.CHILD)
            ),
        )
        # The child stops when it is told to, so the stop succeeds and the
        # executor has nothing left to own.
        outcome = executor.execute("bash", {"command": "true"})
        assert outcome.complete is True, outcome.partial_reason
        assert executor.close() is True
        assert child.poll() is not None, "the process is still running"
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def test_a_call_after_the_close_is_refused(tmp_path: Path) -> None:
    """A closed executor starts nothing new."""
    executor = _executor(tmp_path)
    assert executor.close() is True
    outcome = executor.execute("bash", {"command": "true"})
    assert outcome.ok is False
    assert "closed" in outcome.content, outcome.content


def test_two_one_shot_calls_do_not_interfere(tmp_path: Path) -> None:
    """Two calls at once are two calls: each answers with its own result."""
    executor = _executor(tmp_path)
    results: dict[str, str] = {}
    failures: list[BaseException] = []
    ready = threading.Barrier(2, timeout=30)

    def worker(marker: str) -> None:
        try:
            ready.wait()
            outcome = executor.execute("bash", {"command": f"printf {marker}"})
            results[marker] = outcome.content
        except BaseException as exc:  # the failure belongs to the test thread
            failures.append(exc)

    threads = [
        threading.Thread(target=worker, args=(marker,), daemon=True) for marker in ("a", "b")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    for thread in threads:
        assert not thread.is_alive(), "a call did not finish"
    assert not failures, f"a call raised: {failures[0]!r}"
    assert results == {"a": "a", "b": "b"}
    assert executor.close() is True


def test_the_persistent_shell_serializes_its_calls(tmp_path: Path) -> None:
    """The persistent calls are serialized, and each keeps its own state."""
    executor = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        auto_approve=True,
        state_dir=tmp_path / "state",
        bash_timeout=30,
    )
    (tmp_path / "one").mkdir()
    (tmp_path / "two").mkdir()
    results: dict[str, str] = {}
    failures: list[BaseException] = []
    ready = threading.Barrier(2, timeout=30)

    def worker(name: str) -> None:
        try:
            ready.wait()
            outcome = executor.execute("bash", {"command": f"cd {tmp_path / name} && pwd"})
            results[name] = outcome.content
        except BaseException as exc:  # the failure belongs to the test thread
            failures.append(exc)

    threads = [
        threading.Thread(target=worker, args=(name,), daemon=True) for name in ("one", "two")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    for thread in threads:
        assert not thread.is_alive(), "a call did not finish"
    assert not failures, f"a call raised: {failures[0]!r}"
    # Each call saw its own directory: the cycle is serialized, so one
    # call's `cd` is not overwritten by the other one's.
    assert results["one"].strip().endswith("one"), results["one"]
    assert results["two"].strip().endswith("two"), results["two"]
    assert executor.close() is True


def test_the_persistent_shell_keeps_its_cwd_and_env(tmp_path: Path) -> None:
    """The persistent shell carries its state from one call to the next."""
    executor = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        auto_approve=True,
        state_dir=tmp_path / "state",
        bash_timeout=30,
    )
    (tmp_path / "where").mkdir()
    first = executor.execute(
        "bash", {"command": f"cd {tmp_path / 'where'} && export CGU_MARK=42 && pwd"}
    )
    assert first.ok is True, first.content
    assert first.content.strip().endswith("where"), first.content
    second = executor.execute("bash", {"command": "pwd; echo $CGU_MARK"})
    assert second.ok is True, second.content
    assert second.content.strip().startswith(str(tmp_path / "where")), second.content
    assert "42" in second.content, second.content
    assert executor.close() is True


def _heartbeat(tmp_path: Path) -> tuple[Path, Path, str]:
    """A command that writes to a file for as long as it runs.

    It also says WHICH process it is: the pid is written before the first
    beat, so a test that waits for the pid knows the child really started,
    and knows what to ask about when the child is supposed to be gone.
    """
    beat = tmp_path / "beat"
    pid_file = tmp_path / "pid"
    script = tmp_path / "beat.py"
    script.write_text(
        "import os, sys, time\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "beat = open(sys.argv[1], 'a')\n"
        "while True:\n"
        "    beat.write('x')\n"
        "    beat.flush()\n"
        "    time.sleep(0.02)\n",
        encoding="utf-8",
    )
    return beat, pid_file, f"{sys.executable} {script} {beat}"


def _started(beat: Path, pid_file: Path) -> bool:
    """Did the child start? It wrote its pid, and its heartbeat has content.

    The file existing is not enough: the child opens it before it writes
    to it, so an empty file is a child that has not started working yet.
    """
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if pid_file.exists() and pid_file.read_text().strip() and beat.stat().st_size > 0:
            return True
        time.sleep(0.01)
    return False


def test_a_cancelled_call_stops_its_child(
    tmp_path: Path, stopped_process: Callable[..., tuple[bool, str]]
) -> None:
    """A cancelled call kills the process, and not merely the waiting."""
    executor = _executor(tmp_path)
    beat, pid_file, command = _heartbeat(tmp_path)
    cancelled = threading.Event()
    outcome: dict[str, Any] = {}
    failures: list[BaseException] = []

    def worker() -> None:
        try:
            outcome["result"] = executor.execute("bash", {"command": command}, cancelled=cancelled)
        except BaseException as exc:  # the failure belongs to the test thread
            failures.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert _started(beat, pid_file), "the child never started"
    cancelled.set()
    thread.join(60)
    assert not thread.is_alive(), "the call did not finish"
    assert not failures, f"the call raised: {failures[0]!r}"
    assert "result" in outcome, "the call answered nothing"
    result = outcome["result"]
    assert result.partial_reason == "the command was cancelled", result.partial_reason
    stopped, diagnostics = stopped_process(int(pid_file.read_text()), beat=beat)
    assert stopped, f"the child is still working after the cancellation: {diagnostics}"
    assert executor.close() is True


def test_a_timed_out_call_stops_its_child(
    tmp_path: Path, stopped_process: Callable[..., tuple[bool, str]]
) -> None:
    """A timed-out call kills the process group, and not only the shell."""
    executor = _executor(tmp_path, shell_timeout=5)
    beat, pid_file, command = _heartbeat(tmp_path)
    # The command waits for the descendant to be ready before it idles, so
    # the deadline fires on a child that is certainly running: a heartbeat
    # that never grew would prove nothing.
    outcome = executor.execute(
        "bash",
        {"command": f"{command} & while [ ! -s {pid_file} ]; do sleep 0.05; done; sleep 30"},
    )
    assert "timed out" in outcome.partial_reason, outcome.partial_reason
    assert _started(beat, pid_file), "the child never started"
    stopped, diagnostics = stopped_process(int(pid_file.read_text()), beat=beat)
    assert stopped, f"the child is still working after the timeout: {diagnostics}"
    assert executor.close() is True


def test_the_executor_owns_nothing_after_a_clean_run(tmp_path: Path) -> None:
    """A run that stopped everything of its own closes cleanly."""
    executor = _executor(tmp_path)
    outcome = executor.execute("bash", {"command": "printf hello"})
    assert outcome.ok is True
    assert outcome.content == "hello"
    assert executor.close() is True
    assert executor.close() is True


class _RunFailed(Exception):
    """A run that ended in an error, and left a child behind.

    The library hands the child back with the error, so the error carries
    the handle - this is the shape the executor has to own.
    """

    def __init__(self, message: str, handle: LeftRunning) -> None:
        super().__init__(message)
        self.left_running = handle


def test_an_error_that_carries_a_child_keeps_the_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that ended in an error still owns the child it left behind.

    The error carries the handle, and the executor owns it from the moment
    the error arrives: the handle is registered before the stop is tried,
    so a `close()` in between sees it.
    """
    executor = _executor(tmp_path)
    child = _child(tmp_path)
    try:

        def failing_run_oneshot(command: str, **kwargs: Any) -> shell_tool.ShellResult:
            del command, kwargs
            raise _RunFailed("the run broke", _handle(child, HandleState.CHILD))

        monkeypatch.setattr(shell_tool, "run_oneshot", failing_run_oneshot)
        outcome = executor.execute("bash", {"command": "true"})
        assert outcome.ok is False, outcome.content
        assert "the run broke" in outcome.content, outcome.content
        # The child was stopped, so the executor has nothing left to own.
        assert child.poll() is not None, "the child is still running"
        assert executor.close() is True
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def test_an_error_that_carries_a_child_nobody_could_stop_keeps_it_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child that refused the stop is still the executor's.

    The error does not make the child go away, and the ownership is not
    lost with it: the executor still holds the handle, and its close says
    so.
    """
    executor = _executor(tmp_path)
    child = _child(tmp_path)
    try:

        def failing_run_oneshot(command: str, **kwargs: Any) -> shell_tool.ShellResult:
            del command, kwargs
            raise _RunFailed("the run broke", _handle(child, HandleState.LOST_GROUP))

        monkeypatch.setattr(shell_tool, "run_oneshot", failing_run_oneshot)
        outcome = executor.execute("bash", {"command": "true"})
        assert outcome.ok is False, outcome.content
        assert child.poll() is None, "the child is not running any more"
        assert executor.close() is False, "the executor no longer owns the child"
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)


def test_a_process_that_could_not_be_stopped_is_stopped_by_a_later_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed stop does not lose the ownership, and a later close stops it.

    The stop is made to fail here by the ADAPTER's own boundary function:
    a real child of this user can always be killed, so the operating system
    cannot produce a stop that fails and then succeeds. What is under test
    is the executor's promise, not the library's signal: the handle stays
    owned until a stop is CONFIRMED, the close that could not stop it says
    so, and the next close stops it and says that nothing is left.
    """
    executor = _executor(tmp_path)
    child = _child(tmp_path)
    real_stop = shell_tool.stop_left_running
    attempts: list[Any] = []

    def flaky_stop(handle: Any) -> bool:
        attempts.append(handle)
        if len(attempts) <= 2:
            # The first two stops are refused: the one of the call, and the
            # one of the first close.
            return False
        return real_stop(handle)

    monkeypatch.setattr(shell_tool, "stop_left_running", flaky_stop)
    try:
        _answers_with(
            monkeypatch,
            shell_tool.ShellResult(
                stdout="", stderr="", left_running=_handle(child, HandleState.CHILD)
            ),
        )
        outcome = executor.execute("bash", {"command": "true"})
        assert outcome.complete is False, outcome.partial_reason
        assert "could not be stopped" in outcome.partial_reason, outcome.partial_reason
        assert child.poll() is None, "the child is not running any more"

        # The first close cannot stop it, and it says so.
        assert executor.close() is False
        assert child.poll() is None, "the child is not running any more"

        # The ownership was not lost: the next close stops the child.
        assert executor.close() is True
        assert child.poll() is not None, "the child is still running"
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=30)
