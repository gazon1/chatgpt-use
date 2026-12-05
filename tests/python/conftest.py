"""Fixtures the whole suite shares."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest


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
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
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
