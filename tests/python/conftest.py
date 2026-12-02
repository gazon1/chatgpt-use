"""Fixtures the whole suite shares."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest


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
