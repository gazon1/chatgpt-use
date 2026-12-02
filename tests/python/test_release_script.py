"""`scripts/prepare-release.py` reads the repository it runs in.

The release job and `scripts/release.sh` run it in the checkout on purpose, so
the tags and the log it asks for belong to that checkout — never to the
repository of a caller that happens to export `GIT_DIR` (a git hook does).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _prepare_release():
    """The release script, loaded from the tree (it is not a package module)."""
    spec = importlib.util.spec_from_file_location(
        "prepare_release", ROOT / "scripts" / "prepare-release.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git_init(path: Path, git: Callable[..., str]) -> None:
    """A repository with one commit, so it can carry a tag."""
    git("init", "-q", str(path))
    git(
        "-C",
        str(path),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
    )


def test_the_tags_come_from_the_repository_the_script_runs_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, git: Callable[..., str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_init(repo, git)
    git("-C", str(repo), "tag", "v1.2.3")
    other = tmp_path / "other"
    other.mkdir()
    _git_init(other, git)
    git("-C", str(other), "tag", "v9.9.9")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))

    tags = _prepare_release().git("tag", "--list")

    assert tags.split() == ["v1.2.3"]
