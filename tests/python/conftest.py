"""Fixtures the whole suite shares.

Only the factories that are genuinely shared live here. Everything that
belongs to one adapter, one protocol or one page stays in the module that
tests it: a conftest that grows a fixture per feature is a service locator
nobody can navigate.

The inventory that produced this file is in `docs/testing.md`.
"""

from __future__ import annotations

import ast
import contextlib
import os
import signal
import subprocess
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

import pytest
from hypothesis import settings

from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.receipts import ReceiptStore

#: The Hypothesis profiles. The CI one is bounded: a fixed number of
#: examples and no deadline, so the run does not depend on how fast the
#: machine is. A local run keeps Hypothesis' own profile, where the deadline
#: is a signal that a property got slow.
settings.register_profile("ci", max_examples=50, deadline=None)
settings.load_profile("ci" if os.environ.get("CI") else "default")

#: The signals whose disposition a test may change and must not keep.
#: `SIGALRM` is NOT here: `pytest-timeout` owns it, and restoring it while
#: its timer is armed would turn a pending alarm into a killed process.
RESTORED_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def without_git_environment(env: Mapping[str, str]) -> dict[str, str]:
    """The environment a `git` child gets: the caller's, without any `GIT_*`.

    The suite runs inside a git hook — the pre-push gate is exactly that — and
    a hook exports `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE`. A `git`
    that inherits them answers about the caller's repository instead of the
    directory it was given.
    """
    return {key: value for key, value in env.items() if not key.startswith("GIT_")}


@contextlib.contextmanager
def restored_process_state() -> Generator[None]:
    """The cwd, the environment and the signal handlers are put back.

    The restore happens in a `finally`, so it happens whether the block
    finished or raised: a test that changed a process-global and failed
    before its last line still leaves the state it found.
    """
    cwd = os.getcwd()
    env = dict(os.environ)
    handlers = {sig: signal.getsignal(sig) for sig in RESTORED_SIGNALS}
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.chdir(cwd)
        for key in [key for key in os.environ if key not in env]:
            del os.environ[key]
        for key, value in env.items():
            if os.environ.get(key) != value:
                os.environ[key] = value
        for sig, handler in handlers.items():
            if handler is None:
                # The handler was not set from Python, so there is nothing
                # to put back: Python cannot restore what it never owned.
                continue
            with contextlib.suppress(ValueError, TypeError):
                signal.signal(sig, handler)


@pytest.fixture(autouse=True)
def _the_process_global_state_is_restored() -> Iterator[None]:
    """The cwd, the environment and the signal handlers are the caller's again.

    The suite runs in a shuffled order (issue #58), so a test that changes a
    process-global and fails before its last line hands the next test a state
    nobody wrote. The restore lives in a fixture, so it happens whatever the
    test did — including when the test never got to its own cleanup.
    """
    with restored_process_state():
        yield


@pytest.fixture(scope="session", autouse=True)
def _the_caller_repository_is_not_ours() -> Iterator[None]:
    """No `GIT_*` variable survives into the suite.

    The suite runs inside a git hook — the pre-push gate is exactly that — and
    a hook exports `GIT_DIR`, `GIT_WORK_TREE` and `GIT_INDEX_FILE`. A
    fixture that ran `git init` would then re-initialize the CALLER's
    repository instead of its own: the "re-init: ignored --initial-branch"
    warning, the emptied index, and a push that failed on a repository the
    suite had just touched. The tests are given an environment without them,
    so every repository they create is their own.
    """
    saved = {key: value for key, value in os.environ.items() if key.startswith("GIT_")}
    for key in saved:
        del os.environ[key]
    try:
        yield
    finally:
        os.environ.update(saved)


@pytest.fixture
def git() -> Callable[..., str]:
    """`git` without the caller's `GIT_*`: the caller's repository is not ours.

    The suite runs inside a git hook (the pre-push gate is exactly that), and
    a hook exports `GIT_DIR`: a fixture that ran `git init` would initialize
    the caller's repository instead of its own, and the folder it meant to
    create would not be a checkout at all.
    """

    def run(*args: str, cwd: Path | None = None) -> str:
        env = without_git_environment(os.environ)
        done = subprocess.run(
            ("git", *args),
            cwd=cwd,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout

    return run


@pytest.fixture
def store(tmp_path: Path) -> ReceiptStore:
    """The receipt store, over a temporary home.

    The receipt lifecycle is the durable state of a request, so the modules
    that own it need a store of their own: a home that is empty at the start
    of every test and gone with it.
    """
    return ReceiptStore(Paths(home=tmp_path))


@pytest.fixture
def test_names() -> Callable[[Path], set[str]]:
    """The names of the test functions a file declares.

    The corpus and the contract checkers read the test tree to see who
    decides what; five modules asked the same question of the same file, so
    the question is asked once here.
    """

    def names(path: Path) -> set[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        return {
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name.startswith("test_")
        }

    return names


@pytest.fixture
def wait_for_file() -> Callable[..., None]:
    """Wait for a marker file to appear. The wait is bounded.

    A process test proves its child ran by a file it leaves behind, so it has
    to wait for that file: polling a bounded window, never sleeping for a
    fixed time and hoping.
    """

    def wait(path: Path, seconds: float = 20) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if path.exists():
                return
            time.sleep(0.02)
        raise AssertionError(f"{path} never appeared")

    return wait


@pytest.fixture
def child() -> Iterator[Callable[..., subprocess.Popen[Any]]]:
    """A child process whose pipes are closed when the test ends.

    The OS tests start real children and read their stderr. A pipe that is
    left to the collector is closed at an unpredictable moment and warns
    about it on the way out — which the strict warning policy turns into a
    failure about a pipe nobody read. The pipes are closed here instead, once
    the test is over, whatever the test did. A child the test left running is
    stopped and reaped here too: a test that failed never reaches its own
    cleanup.
    """
    spawned: list[subprocess.Popen[Any]] = []

    def spawn(
        args: Sequence[str],
        *,
        stdout: int | IO[Any] | None = None,
        stderr: int | IO[Any] | None = None,
        stdin: int | IO[Any] | None = None,
        cwd: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        start_new_session: bool = False,
    ) -> subprocess.Popen[Any]:
        process = subprocess.Popen(
            list(args),
            stdout=stdout,
            stderr=stderr,
            stdin=stdin,
            cwd=cwd,
            env=env,
            start_new_session=start_new_session,
        )
        spawned.append(process)
        return process

    yield spawn

    for process in spawned:
        for stream in (process.stdout, process.stderr, process.stdin):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()
        _stop(process)


def _stop(process: subprocess.Popen[Any]) -> None:
    """Stop a child the test left running, and reap it.

    A test that failed or timed out never reaches its own cleanup, and its
    child would outlive the suite: still running, still holding its pipes.
    """
    if process.poll() is None:
        with contextlib.suppress(OSError):
            process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)
