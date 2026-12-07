"""The suite is isolated: it inherits nothing and leaves nothing behind.

The suite runs in a shuffled order (issue #58), so a test that only passed
because of the order it ran in passed by luck: nobody knew it, and the
shuffle would have broken it. Two things make the order irrelevant.

* The environment the caller had is not the environment the tests run in.
  The pre-push gate is a git hook, and a hook exports `GIT_DIR`: a `git`
  that inherits it answers about the caller's repository instead of the
  directory it was given — the failure of issue #42, in the suite that
  guards the fix.
* The process-global state a test changes — the cwd, the environment, the
  signal handlers — is put back when the test ends, whether it passed or
  failed. Otherwise the next test, in whatever order the shuffle picked,
  inherits a state nobody wrote.

These are the tests that hold both properties down.
"""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path

import pytest

from conftest import RESTORED_SIGNALS, restored_process_state, without_git_environment


def test_the_suite_does_not_inherit_the_callers_git_environment() -> None:
    """No `GIT_*` variable survives into the suite.

    The pre-push gate is a git hook, and a hook exports `GIT_DIR`,
    `GIT_WORK_TREE` and `GIT_INDEX_FILE`. A test that ran `git init` would
    then initialize the CALLER's repository, and the suite would push into a
    repository it had just emptied.
    """
    inherited = sorted(key for key in os.environ if key.startswith("GIT_"))
    assert inherited == [], f"the suite inherited {inherited}"


def test_a_git_child_of_the_suite_is_not_redirected(tmp_path: Path) -> None:
    """A plain folder is still a plain folder for the suite's `git`.

    The child inherits the suite's environment — the environment the session
    fixture cleaned. If a `GIT_*` had survived, this `git` would answer about
    the caller's repository instead of failing.
    """
    done = subprocess.run(
        ("git", "-C", str(tmp_path), "rev-parse", "--git-dir"),
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0, f"a plain folder answered as a clone: {done.stdout!r}"


def test_the_git_environment_is_dropped() -> None:
    """The `GIT_*` variables are the ones that go, and nothing else does."""
    scrubbed = without_git_environment(
        {
            "GIT_DIR": "/other/.git",
            "GIT_WORK_TREE": "/other",
            "GIT_INDEX_FILE": "/other/index",
            "PATH": "/usr/bin",
            "HOME": "/home/someone",
        }
    )
    assert scrubbed == {"PATH": "/usr/bin", "HOME": "/home/someone"}


def test_the_process_global_state_is_restored_after_a_failure(tmp_path: Path) -> None:
    """A test that fails before its last line still leaves the state it found.

    The restore is in a `finally`, so the failure is the case that matters:
    a test that raises on its last line is exactly the one whose own cleanup
    never ran.
    """
    cwd = os.getcwd()
    with pytest.raises(RuntimeError), restored_process_state():
        os.chdir(tmp_path)
        os.environ["CHATGPT_USE_LEAKED_BY_A_TEST"] = "1"
        raise RuntimeError("the test failed")
    assert os.getcwd() == cwd
    assert "CHATGPT_USE_LEAKED_BY_A_TEST" not in os.environ


def test_the_signal_handlers_are_restored() -> None:
    """The disposition of a signal is the caller's again afterwards."""
    before = {sig: signal.getsignal(sig) for sig in RESTORED_SIGNALS}
    with restored_process_state():
        for sig in RESTORED_SIGNALS:
            signal.signal(sig, signal.SIG_IGN)
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    assert {sig: signal.getsignal(sig) for sig in RESTORED_SIGNALS} == before


def test_the_global_state_fixture_runs_for_every_test(request: pytest.FixtureRequest) -> None:
    """The restore is not opt-in: it is in the closure of every test."""
    assert "_the_process_global_state_is_restored" in request.fixturenames
