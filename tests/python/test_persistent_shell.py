"""The persistent shell's wrapper: a STATIC script and a data transport.

Issue #103: the wrapper used to be shell source assembled with f-strings,
with the state directory interpolated into it. These tests are the proof that
the new one keeps the behaviour and loses the interpolation.
"""

from __future__ import annotations

import os
import stat
import threading
import time
from importlib.resources import files
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from chatgpt_use.adapters.tools import shell as shell_tool
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode

#: The names a state directory may have and still work. Every one of them
#: breaks a wrapper that interpolates the path into shell source.
AWKWARD_NAMES = (
    "plain",
    "with space",
    "with'quote",
    'with"quote',
    "with$dollar",
    "with;semi",
    "with`tick`",
    "with\nnewline",
    "with*glob",
)


def _executor(
    tmp_path: Path,
    state: Path,
    *,
    bash_timeout: int = 30,
    permission_mode: PermissionMode = PermissionMode.safe,
    cancelled: threading.Event | None = None,
) -> ToolExecutor:
    return ToolExecutor.persistent(
        cwd=tmp_path,
        state_dir=state,
        bash_timeout=bash_timeout,
        permission_mode=permission_mode,
        cancelled=cancelled,
    )


def _bash(executor: ToolExecutor, command: str) -> str:
    return executor.execute("bash", {"command": command}).content


# -- the wrapper itself ------------------------------------------------------


def test_the_wrapper_is_the_checked_in_script(tmp_path: Path) -> None:
    """The shell program is the checked-in script, not an assembled one."""
    wrapper = shell_tool._wrapper()
    on_disk = files("chatgpt_use.adapters.tools").joinpath("persistent_shell.sh")
    assert wrapper == on_disk.read_text(encoding="utf-8")
    # No path is interpolated into it: the state directory travels in the
    # reserved variable and the command in the positional parameter.
    assert str(tmp_path) not in wrapper
    assert shell_tool.STATE_DIR_ENV in wrapper


def test_the_source_no_longer_quotes_paths() -> None:
    """The helper that quoted a path for the shell source is gone."""
    source = Path(shell_tool.__file__).read_text(encoding="utf-8")
    assert "_quote" not in source
    assert "_persistent_command" not in source


def test_the_transport_variable_is_reserved_and_never_reaches_the_command(
    tmp_path: Path,
) -> None:
    """The internal channel is invisible to the command and to the user env."""
    state = tmp_path / "state"
    ex = _executor(tmp_path, state)
    try:
        assert shell_tool.STATE_DIR_ENV not in _bash(ex, "env")
        # It is not saved as one of the user's exports either.
        _bash(ex, f"export {shell_tool.STATE_DIR_ENV}=mine")
        assert shell_tool.STATE_DIR_ENV not in _bash(ex, "env")
    finally:
        ex.close()


def test_a_user_value_of_the_transport_name_does_not_redirect_the_state(
    tmp_path: Path,
) -> None:
    """A value the user exported cannot make the wrapper save somewhere else."""
    state = tmp_path / "state"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    ex = _executor(tmp_path, state)
    try:
        _bash(ex, f"export {shell_tool.STATE_DIR_ENV}='{elsewhere}'")
        _bash(ex, "cd sub")
        # The state stayed in the server's directory, not in the user's.
        assert not (elsewhere / "cwd").exists()
        assert (state / "cwd").exists()
    finally:
        ex.close()


# -- the state directory's path ----------------------------------------------


@pytest.mark.parametrize("name", AWKWARD_NAMES)
def test_a_state_directory_with_an_awkward_name_works(tmp_path: Path, name: str) -> None:
    """The path is DATA now, so any name in it is just a name."""
    (tmp_path / "sub").mkdir()
    state = tmp_path / name
    ex = _executor(tmp_path, state)
    try:
        _bash(ex, "cd sub")
        assert _bash(ex, "pwd").strip().endswith("sub")
        _bash(ex, "export CGU_MARK=hello")
        assert "hello" in _bash(ex, "echo $CGU_MARK")
    finally:
        ex.close()


def test_the_state_directory_is_owner_only_and_the_files_are_too(tmp_path: Path) -> None:
    state = tmp_path / "state"
    ex = _executor(tmp_path, state)
    try:
        _bash(ex, "export CGU_MARK=hello")
        assert stat.S_IMODE(state.stat().st_mode) == 0o700
        assert stat.S_IMODE((state / "env").stat().st_mode) == 0o600
        assert stat.S_IMODE((state / "cwd").stat().st_mode) == 0o600
    finally:
        ex.close()


def test_a_state_directory_that_is_not_private_is_refused(tmp_path: Path) -> None:
    """A world-readable state directory would leak the inherited secrets."""
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    os.chmod(state, 0o755)
    with pytest.raises(ValueError, match="owner-only"):
        shell_tool.persistent_shell(
            "pwd",
            cwd=tmp_path,
            mode=PermissionMode.trusted,
            state_dir=state,
        )


# -- the behaviour that has to survive --------------------------------------


def test_the_cwd_and_the_exported_environment_carry_over(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    ex = _executor(tmp_path, tmp_path / "state")
    try:
        _bash(ex, "cd sub")
        assert _bash(ex, "pwd").strip().endswith("sub")
        _bash(ex, "export CGU_MARK=hello")
        assert "hello" in _bash(ex, "echo $CGU_MARK")
        # An unset variable stays unset.
        _bash(ex, "export CGU_MARK=")
        assert _bash(ex, 'echo "[$CGU_MARK]"').strip() == "[]"
    finally:
        ex.close()


def test_a_failing_command_keeps_its_exit_status_and_its_state(tmp_path: Path) -> None:
    ex = _executor(tmp_path, tmp_path / "state")
    try:
        content = _bash(ex, "echo out; exit 3")
        assert "out" in content
        assert "exit code: 3" in content
        # The state is still saved: the command ran, so the shell is the
        # same session afterwards.
        _bash(ex, "export CGU_MARK=hello")
        assert "hello" in _bash(ex, "echo $CGU_MARK")
    finally:
        ex.close()


def test_a_command_that_fails_to_start_keeps_the_session_alive(tmp_path: Path) -> None:
    ex = _executor(tmp_path, tmp_path / "state")
    try:
        content = _bash(ex, "this-command-does-not-exist")
        assert "not found" in content
        assert "exit code:" in content
        assert "hello" in _bash(ex, "export CGU_MARK=hello; echo $CGU_MARK")
    finally:
        ex.close()


def test_a_timed_out_command_is_killed_and_reports_the_timeout(tmp_path: Path) -> None:
    ex = _executor(tmp_path, tmp_path / "state", bash_timeout=1)
    try:
        content = _bash(ex, "sleep 30")
        assert "timed out after 1s" in content
    finally:
        ex.close()


def test_a_cancelled_command_is_stopped_and_reports_the_cancellation(tmp_path: Path) -> None:
    cancelled = threading.Event()
    ex = _executor(tmp_path, tmp_path / "state", cancelled=cancelled)
    try:
        threading.Timer(0.2, cancelled.set).start()
        content = _bash(ex, "sleep 30")
        assert "cancelled" in content
    finally:
        ex.close()


def test_the_child_exits_after_every_command(tmp_path: Path) -> None:
    """There is no daemon: the shell is a fresh process per call."""
    ex = _executor(tmp_path, tmp_path / "state")
    try:
        first = _bash(ex, "echo $$; sleep 0.2; echo done")
        second = _bash(ex, "echo $$")
        assert first.strip().endswith("done")
        # A different process: the first one is gone.
        assert first.splitlines()[0] != second.strip()
    finally:
        ex.close()


def test_the_lock_serializes_the_whole_cycle(tmp_path: Path) -> None:
    """Two calls are never inside the restore/run/save cycle at once."""
    ex = _executor(tmp_path, tmp_path / "state")
    inside = 0
    peak = 0
    guard = threading.Lock()
    original = shell_tool.persistent_shell

    def slow(*args: Any, **kwargs: Any) -> Any:
        nonlocal inside, peak
        with guard:
            inside += 1
            peak = max(peak, inside)
        try:
            time.sleep(0.05)
            return original(*args, **kwargs)
        finally:
            with guard:
                inside -= 1

    with mock.patch("chatgpt_use.adapters.tools.executor.shell_tool.persistent_shell", slow):
        threads = [
            threading.Thread(target=_bash, args=(ex, f"export V{index}=1; echo ok"))
            for index in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    try:
        assert peak == 1, "two calls were inside the cycle at the same time"
    finally:
        ex.close()


def test_concurrent_calls_do_not_lose_each_others_state(tmp_path: Path) -> None:
    ex = _executor(tmp_path, tmp_path / "state")
    errors: list[BaseException] = []

    def run(index: int) -> None:
        try:
            _bash(ex, f"export VAR{index}=set; echo ok")
        except BaseException as exc:  # the failure belongs to the thread
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    try:
        assert errors == []
    finally:
        ex.close()


# -- the environment the child sees ------------------------------------------


def test_the_filtered_environment_stays_filtered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CGU_TEST_TOKEN", "leaked")
    ex = _executor(tmp_path, tmp_path / "state", permission_mode=PermissionMode.safe)
    try:
        content = _bash(ex, "env")
        assert "leaked" not in content
    finally:
        ex.close()


def test_the_inherited_environment_stays_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CGU_TEST_PLAIN", "kept")
    ex = _executor(tmp_path, tmp_path / "state", permission_mode=PermissionMode.dangerous)
    try:
        assert "kept" in _bash(ex, "env")
    finally:
        ex.close()


def test_the_server_environment_is_not_changed(tmp_path: Path) -> None:
    before = dict(os.environ)
    ex = _executor(tmp_path, tmp_path / "state")
    try:
        _bash(ex, "export CGU_MARK=hello")
    finally:
        ex.close()
    assert dict(os.environ) == before
    assert shell_tool.STATE_DIR_ENV not in os.environ


def test_the_command_sees_no_positional_parameters(tmp_path: Path) -> None:
    """The wrapper's own parameters never reach the command."""
    ex = _executor(tmp_path, tmp_path / "state")
    try:
        assert _bash(ex, 'echo "[$1]"').strip() == "[]"
    finally:
        ex.close()


def test_a_command_cannot_redirect_the_state_with_a_reserved_name(tmp_path: Path) -> None:
    """The wrapper's own variables are read-only: a command cannot move the state."""
    state = tmp_path / "state"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / "sub").mkdir()
    ex = _executor(tmp_path, state)
    try:
        _bash(ex, "cd sub")
        content = _bash(ex, f"__cgu_shell_state='{elsewhere}'; echo clobbered")
        # The assignment failed, so the command stopped there...
        assert "clobbered" not in content
        assert "read" in content.lower()
        # ...and the state stayed where the server put it.
        assert not (elsewhere / "cwd").exists()
        assert (state / "cwd").read_text().strip().endswith("sub")
    finally:
        ex.close()
