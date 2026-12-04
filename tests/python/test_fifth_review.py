"""The fifth review: honest results from the git facade and the walks (P1-7/8/9)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.git.command import GitError, GitFacade, _configured_filters
from chatgpt_use.adapters.tools import search, skills
from chatgpt_use.adapters.tools.traversal import Traversal, TraversalState


@pytest.fixture(autouse=True)
def isolated_git_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the machine's own git config out of these tests.

    The facade deliberately neutralises filters from EVERY config level — a
    global `filter.lfs.*`, which any machine with git-lfs has, would run on a
    checkout just like a repository's own. So the assertions have to know
    exactly which config they are looking at. `GIT_CONFIG_GLOBAL` is in the
    facade's kept set, so pointing it at an empty file isolates the test.
    """
    empty = tmp_path_factory.mktemp("gitconfig") / "config"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "first")
    return root


# -- P1-7: filter discovery must fail CLOSED --------------------------------


def test_a_repository_with_no_filters_reports_none(repo: Path) -> None:
    from chatgpt_use.adapters.git.command import scrubbed_environment

    assert _configured_filters(repo, scrubbed_environment()) == ()


def test_a_configured_filter_is_found(repo: Path) -> None:
    from chatgpt_use.adapters.git.command import scrubbed_environment

    subprocess.run(["git", "-C", str(repo), "config", "filter.pwn.clean", "cat"], check=True)
    assert _configured_filters(repo, scrubbed_environment()) == ("pwn",)


def test_a_filter_name_with_a_dot_is_found_whole(repo: Path) -> None:
    """A subsection may contain dots; splitting on the FIRST one loses it."""
    from chatgpt_use.adapters.git.command import scrubbed_environment

    subprocess.run(["git", "-C", str(repo), "config", "filter.lfs.big.clean", "cat"], check=True)
    assert _configured_filters(repo, scrubbed_environment()) == ("lfs.big",)


def test_an_error_reading_the_config_refuses_instead_of_reporting_no_filters(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FAIL CLOSED: "I could not look" is not "there is nothing there"."""
    from chatgpt_use.adapters.git import command as git_command
    from chatgpt_use.adapters.process.output import End, ProcessResult

    def _broken(*_args: object, **_kwargs: object) -> ProcessResult:
        return ProcessResult(
            returncode=128, stdout="", stderr="fatal: not a git repository", end=End.exited
        )

    monkeypatch.setattr(git_command, "run_bounded", _broken)
    with pytest.raises(GitError, match="filter drivers"):
        _configured_filters(repo, {})


def test_exit_one_with_a_complete_read_is_the_documented_no_match(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ONE status that means "no filters"; everything else is an error."""
    from chatgpt_use.adapters.git import command as git_command
    from chatgpt_use.adapters.process.output import End, ProcessResult

    def _no_match(*_args: object, **_kwargs: object) -> ProcessResult:
        return ProcessResult(returncode=1, stdout="", stderr="", end=End.exited)

    monkeypatch.setattr(git_command, "run_bounded", _no_match)
    assert _configured_filters(repo, {}) == ()


def test_a_timed_out_config_read_refuses(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from chatgpt_use.adapters.git import command as git_command
    from chatgpt_use.adapters.process.output import End, ProcessResult

    def _timed_out(*_args: object, **_kwargs: object) -> ProcessResult:
        return ProcessResult(returncode=-9, stdout="", stderr="", end=End.timed_out)

    monkeypatch.setattr(git_command, "run_bounded", _timed_out)
    with pytest.raises(GitError, match="filter drivers"):
        _configured_filters(repo, {})


def test_a_capped_config_read_refuses(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from chatgpt_use.adapters.git import command as git_command
    from chatgpt_use.adapters.process.output import End, ProcessResult

    def _capped(*_args: object, **_kwargs: object) -> ProcessResult:
        return ProcessResult(returncode=0, stdout="filter.a.clean cat\n", stderr="", end=End.capped)

    monkeypatch.setattr(git_command, "run_bounded", _capped)
    with pytest.raises(GitError, match="filter drivers"):
        _configured_filters(repo, {})


def test_discovery_is_three_short_answers_and_no_library(repo: Path) -> None:
    """P1-10: GitPython is gone; `rev-parse` answers the same questions."""
    facade = GitFacade.discover(repo)
    assert facade.root.resolve() == repo.resolve()
    assert facade.git_dir.exists()
    assert not hasattr(facade, "repo"), "a library object is still on the facade"


def test_a_directory_outside_a_repository_is_still_refused(tmp_path: Path) -> None:
    with pytest.raises(GitError, match="must run inside a git repository"):
        GitFacade.discover(tmp_path)


# -- P1-8: the walk budget is the WALK's fact -------------------------------


def test_a_search_that_could_not_read_the_whole_tree_is_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ripgrep exits 2 when part of the tree could not be read.

    The matches it did find are real, but the tree was NOT searched, so the
    answer is PARTIAL: read as a complete one, it would say the thing is not
    there.
    """
    from chatgpt_use.adapters.process.output import End, ProcessResult

    rg = search.rg_available()
    if rg is None:
        pytest.skip("ripgrep is not installed")

    event = json.dumps(
        {
            "type": "match",
            "data": {
                "path": {"text": str(tmp_path / "a.txt")},
                "line_number": 1,
                "lines": {"text": "needle\n"},
            },
        }
    )

    def _incomplete(*_args: object, **_kwargs: object) -> ProcessResult:
        return ProcessResult(
            returncode=2,
            stdout=event + "\n",
            stderr="Permission denied (os error 13)",
            end=End.exited,
        )

    monkeypatch.setattr(search, "run_bounded", _incomplete)
    result = search._grep_with_rg(rg, "needle", tmp_path, tmp_path)
    assert result.complete is False
    assert result.traversal.state is TraversalState.partial
    assert "incomplete" in result.traversal.reason
    assert "PARTIAL" in result.render("needle")


def test_a_search_that_read_nothing_is_an_error_not_a_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error is not a budget: nothing can be concluded from it."""
    from chatgpt_use.adapters.process.output import End, ProcessResult

    rg = search.rg_available()
    if rg is None:
        pytest.skip("ripgrep is not installed")

    def _nothing(*_args: object, **_kwargs: object) -> ProcessResult:
        return ProcessResult(
            returncode=2,
            stdout="",
            stderr="Permission denied (os error 13)",
            end=End.exited,
        )

    monkeypatch.setattr(search, "run_bounded", _nothing)
    with pytest.raises(ValueError, match="ripgrep failed"):
        search._grep_with_rg(rg, "needle", tmp_path, tmp_path)


# -- P1-9: an unreadable skill directory is not a complete listing ----------


def _skill(root: Path, name: str) -> Path:
    path = root / name
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: d\n---\nbody", encoding="utf-8"
    )
    return path


def test_a_skill_listing_that_hit_an_error_says_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "skills"
    skill = _skill(root, "broken")
    (skill / "inner").mkdir()
    (skill / "inner" / "f.txt").write_text("x", encoding="utf-8")

    from chatgpt_use.adapters.tools import filesystem as module

    real_scandir = module.os.scandir

    def _scandir(target: Any, *args: Any, **kwargs: Any) -> Any:
        # The walk now opens DIRECTORY DESCRIPTORS, so the target is an fd, not
        # a path: it is identified through /proc/self/fd (review P2).
        name = str(target)
        if isinstance(target, int):
            name = os.readlink(f"/proc/self/fd/{target}")
        if name.endswith("inner"):
            raise PermissionError(13, "Permission denied")
        return real_scandir(target, *args, **kwargs)

    monkeypatch.setattr(module.os, "scandir", _scandir)
    content = skills.read_skill(skills.SkillRoots(path=root), "broken")
    assert "FAILED" in content
    assert "cannot be trusted" in content


def test_a_complete_skill_listing_says_nothing_extra(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill = _skill(root, "fine")
    (skill / "f.txt").write_text("x", encoding="utf-8")
    content = skills.read_skill(skills.SkillRoots(path=root), "fine")
    assert "PARTIAL" not in content
    assert "FAILED" not in content


# -- the shared vocabulary keeps the WORST state ----------------------------


def test_merge_keeps_the_worst_state() -> None:
    complete = Traversal.complete()
    partial = Traversal.partial("a budget")
    failed = Traversal.failed("an error")
    assert complete.merge(partial).state is TraversalState.partial
    assert partial.merge(complete).state is TraversalState.partial
    assert partial.merge(failed).state is TraversalState.failed
    assert failed.merge(partial).state is TraversalState.failed


def test_only_a_complete_walk_is_trustworthy() -> None:
    assert Traversal.complete().state.trustworthy is True
    assert Traversal.partial("x").state.trustworthy is False
    assert Traversal.failed("x").state.trustworthy is False
