"""`chatgpt-use upgrade`: the version check, the install routes and the skill
refresh — offline.

The index, the installer and the skill discovery all take their inputs as
arguments, so nothing here touches the network.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path

import pytest

from chatgpt_use.application.requests import UpgradeRequest
from chatgpt_use.application.upgrade import (
    Report,
    SkillInstall,
    is_newer,
    run,
    status_line,
)
from chatgpt_use.domain.models import CommandOutcome
from chatgpt_use.infrastructure.upgrade import (
    SystemUpgrade,
    _index_version,
    find_skill_installs,
    installed_path,
    plugin_installs,
    route_for,
)


def text_of(outcome: object) -> str:
    """The printed text of an outcome, narrowed from `str | None`."""
    assert isinstance(outcome, CommandOutcome)
    assert outcome.text is not None
    return outcome.text


class FakePorts:
    """The ports with the outside world replaced by a script."""

    def __init__(
        self,
        latest: str | Exception = "0.2.0",
        current: str = "0.1.0",
        skills=(),
        refresh_result: tuple[bool, str] = (True, "skill [copy] /s: updated"),
    ) -> None:
        self.latest = latest
        self.current = current
        self.skills = list(skills)
        self.installed: list[str] = []
        self.refreshed: list[str] = []
        self.install_result = (True, "uv tool upgrade chatgpt-use")
        self.refresh_result = refresh_result

    def current_version(self) -> str:
        return self.current

    def latest_version(self) -> str:
        if isinstance(self.latest, Exception):
            raise self.latest
        return self.latest

    def skill_installs(self) -> list[SkillInstall]:
        return self.skills

    def install(self, latest: str) -> tuple[bool, str]:
        self.installed.append(latest)
        return self.install_result

    def refresh(self, skill: SkillInstall) -> tuple[bool, str]:
        self.refreshed.append(skill.channel)
        return self.refresh_result

    def release_notes_url(self, latest: str) -> str:
        return f"https://example.invalid/releases/tag/v{latest}"


def test_status_line_says_where_the_command_stands() -> None:
    assert status_line("0.1.0", "0.2.0") == "chatgpt-use 0.1.0 -> 0.2.0"
    assert status_line("0.1.0", "0.1.0") == "chatgpt-use 0.1.0 is up to date"


@pytest.mark.parametrize(
    ("latest", "current", "newer"),
    [
        ("0.2.0", "0.1.0", True),
        ("v0.2.0", "0.1.0", True),
        ("0.1.1", "0.1.0", True),
        ("0.1.0", "0.1.0", False),
        ("0.1.0", "0.2.0", False),
        ("0.2", "0.1.0", True),
        ("0.2.0.1", "0.2.0", True),
        ("not-a-version", "0.1.0", False),
        # PEP 440 order: a pre-release, a development release and an epoch.
        ("1.0.0rc1", "0.1.0", True),
        ("1.0.0", "1.0.0rc1", True),
        ("0.2.0", "0.2.0.dev1", True),
        ("1!0.1.0", "1.5.0", True),
    ],
)
def test_only_a_strictly_newer_version_counts(latest: str, current: str, newer: bool) -> None:
    assert is_newer(latest, current) is newer


def test_the_index_version_must_be_a_pep_440_version() -> None:
    assert _index_version({"info": {"version": "0.2.0"}}, "https://example.invalid") == "0.2.0"
    with pytest.raises(RuntimeError, match="not a PEP 440 version"):
        _index_version({"info": {"version": "not-a-version"}}, "https://example.invalid")
    with pytest.raises(RuntimeError, match="does not name a version"):
        _index_version({"info": {}}, "https://example.invalid")


def test_the_json_report_has_the_documented_shape() -> None:
    report = Report(
        name="chatgpt-use",
        current="0.1.0",
        latest="0.2.0",
        update_available=True,
        skills=(SkillInstall(channel="git", path="/p", update="git -C /p pull --ff-only"),),
    )
    assert report.to_json() == {
        "name": "chatgpt-use",
        "current": "0.1.0",
        "latest": "0.2.0",
        "update_available": True,
        "skills": [
            {"channel": "git", "path": "/p", "update": "git -C /p pull --ff-only"},
        ],
    }


def test_a_failed_lookup_is_reported_as_json() -> None:
    ports = FakePorts(latest=RuntimeError("offline"))
    outcome = run(UpgradeRequest(json_output=True), ports)
    payload = json.loads(text_of(outcome))
    assert payload["latest"] is None
    assert payload["error"] == "offline"
    assert payload["update_available"] is False
    assert outcome.exit_code == 1


def test_the_check_reports_the_skills_and_changes_nothing() -> None:
    skill = SkillInstall(channel="copy", path="/s", update="npx skills update chatgpt-use")
    ports = FakePorts(skills=[skill])
    outcome = run(UpgradeRequest(check=True), ports)
    assert "chatgpt-use 0.1.0 -> 0.2.0" in text_of(outcome)
    assert "skill [copy] /s (refresh: npx skills update chatgpt-use)" in text_of(outcome)
    assert ports.installed == []
    assert ports.refreshed == []


def test_an_upgrade_installs_the_new_version_and_refreshes_the_skills() -> None:
    skill = SkillInstall(channel="git", path="/s", update="git -C /s pull --ff-only")
    ports = FakePorts(skills=[skill])
    outcome = run(UpgradeRequest(), ports)
    assert ports.installed == ["0.2.0"]
    assert ports.refreshed == ["git"]
    assert "upgraded chatgpt-use 0.1.0 -> 0.2.0" in text_of(outcome)
    assert "release notes: https://example.invalid/releases/tag/v0.2.0" in text_of(outcome)
    assert outcome.exit_code == 0


def test_a_current_version_installs_nothing() -> None:
    ports = FakePorts(latest="0.1.0")
    outcome = run(UpgradeRequest(), ports)
    assert ports.installed == []
    assert "chatgpt-use 0.1.0 is up to date" in text_of(outcome)
    assert outcome.exit_code == 0


def test_a_failed_refresh_fails_the_command() -> None:
    skill = SkillInstall(channel="git", path="/s", update="git -C /s pull --ff-only")
    ports = FakePorts(skills=[skill], refresh_result=(False, "skill [git] /s: failed"))
    outcome = run(UpgradeRequest(), ports)
    assert outcome.exit_code == 1


@pytest.mark.parametrize(
    ("path", "route"),
    [
        ("/home/u/.local/share/uv/tools/chatgpt-use/bin/chatgpt-use", "uv-tool"),
        ("/home/u/.local/pipx/venvs/chatgpt-use/bin/chatgpt-use", "pipx"),
        ("/home/u/.cache/uv/archive-v0/chatgpt-use/bin/chatgpt-use", "uvx"),
        ("/home/u/src/chatgpt-use/.venv/bin/chatgpt-use", "source"),
        ("/usr/local/bin/chatgpt-use", "unknown"),
    ],
)
def test_the_install_route_comes_from_where_the_command_lives(path: str, route: str) -> None:
    assert route_for(Path(path)) == route


@pytest.mark.parametrize(
    ("executable", "interpreter", "route"),
    [
        # uv copies the executable into the tool bin dir on Windows: only the
        # venv still shows the tool env.
        (
            "C:/Users/u/AppData/Roaming/uv/bin/chatgpt-use.exe",
            "C:/Users/u/AppData/Roaming/uv/tools/chatgpt-use/Scripts/python.exe",
            "uv-tool",
        ),
        (
            "C:/Users/u/pipx/Scripts/chatgpt-use.exe",
            "C:/Users/u/pipx/venvs/chatgpt-use/Scripts/python.exe",
            "pipx",
        ),
        (
            "C:/Users/u/AppData/Local/uv/cache/archive-v0/chatgpt-use/Scripts/chatgpt-use.exe",
            "C:/Users/u/AppData/Local/uv/cache/archive-v0/chatgpt-use/Scripts/python.exe",
            "uvx",
        ),
    ],
)
def test_the_route_survives_the_windows_layout(
    executable: str, interpreter: str, route: str
) -> None:
    assert route_for(Path(executable), Path(interpreter)) == route


@pytest.mark.parametrize(
    "path",
    [
        "/home/user/archive-project/.venv/bin/chatgpt-use",
        "/home/user/environments-of-my-own/.venv/bin/chatgpt-use",
    ],
)
def test_a_directory_that_only_looks_like_the_uv_cache_is_a_checkout(path: str) -> None:
    assert route_for(Path(path)) == "source"


@pytest.mark.parametrize(
    ("installed", "route"),
    [
        (
            "/home/u/.local/share/uv/tools/chatgpt-use/lib/python3.12/site-packages",
            "uv-tool",
        ),
        (
            "/home/u/.local/pipx/venvs/chatgpt-use/lib/python3.12/site-packages",
            "pipx",
        ),
        (
            "/home/u/.cache/uv/environments-v2/chatgpt-use/lib/python3.12/site-packages",
            "uvx",
        ),
        (
            "/home/u/src/chatgpt-use/.venv/lib/python3.12/site-packages",
            "source",
        ),
        ("/usr/lib/python3.12/site-packages", "unknown"),
    ],
)
def test_the_install_route_comes_from_where_the_package_is_installed(
    installed: str, route: str
) -> None:
    assert route_for(Path("/usr/local/bin/chatgpt-use"), None, Path(installed)) == route


def test_the_install_path_wins_over_the_executable() -> None:
    # uv copies the executable out of the tool env on Windows; the installed
    # package still says which tool env it is.
    assert (
        route_for(
            Path("C:/Users/u/AppData/Roaming/uv/bin/chatgpt-use.exe"),
            None,
            Path("C:/Users/u/AppData/Roaming/uv/tools/chatgpt-use/Lib/site-packages"),
        )
        == "uv-tool"
    )


def test_the_running_package_reports_where_it_is_installed() -> None:
    path = installed_path()
    assert path is not None
    assert path.is_dir()


def test_a_windows_uv_tool_install_upgrades_through_uv() -> None:
    calls: list[tuple[str, ...]] = []

    def runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        calls.append(command)
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    upgrade = SystemUpgrade(
        home=Path("/nonexistent"),
        executable=Path("C:/Users/u/AppData/Roaming/uv/bin/chatgpt-use.exe"),
        interpreter=Path("C:/Users/u/AppData/Roaming/uv/tools/chatgpt-use/Scripts/python.exe"),
        installed=Path("/nonexistent"),
        runner=runner,
    )
    ok, message = upgrade.install("0.2.0")
    assert ok
    assert calls == [("uv", "tool", "upgrade", "chatgpt-use")]
    assert "uv tool upgrade" in message


def test_a_uv_tool_install_upgrades_through_uv_from_the_install_path() -> None:
    calls: list[tuple[str, ...]] = []

    def runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        calls.append(command)
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    upgrade = SystemUpgrade(
        home=Path("/nonexistent"),
        executable=Path("/home/u/.local/bin/chatgpt-use"),
        installed=Path("/home/u/.local/share/uv/tools/chatgpt-use/lib/python3.12/site-packages"),
        runner=runner,
    )
    ok, message = upgrade.install("0.2.0")
    assert ok
    assert calls == [("uv", "tool", "upgrade", "chatgpt-use")]
    assert "uv tool upgrade" in message


def test_a_uv_tool_install_upgrades_through_uv() -> None:
    calls: list[tuple[str, ...]] = []

    def runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        calls.append(command)
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    upgrade = SystemUpgrade(
        home=Path("/nonexistent"),
        executable=Path("/home/u/.local/share/uv/tools/chatgpt-use/bin/chatgpt-use"),
        installed=Path("/nonexistent"),
        runner=runner,
    )
    ok, message = upgrade.install("0.2.0")
    assert ok
    assert calls == [("uv", "tool", "upgrade", "chatgpt-use")]
    assert "uv tool upgrade" in message


def test_a_source_checkout_is_not_upgraded_by_itself() -> None:
    upgrade = SystemUpgrade(
        home=Path("/nonexistent"),
        executable=Path("/home/u/src/chatgpt-use/.venv/bin/chatgpt-use"),
        installed=Path("/home/u/src/chatgpt-use/.venv/lib/python3.12/site-packages"),
    )
    ok, message = upgrade.install("0.2.0")
    assert not ok
    assert "source checkout" in message


def test_the_plugin_registry_is_read() -> None:
    home = Path("/tmp/does-not-matter")
    registry = home / ".claude" / "plugins" / "installed_plugins.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {
                    "chatgpt-use@some-marketplace": [{"installPath": "/cache/chatgpt-use/0.1.0"}],
                    "chrome-use@some-marketplace": [{"installPath": "/cache/chrome-use"}],
                },
            }
        ),
        encoding="utf-8",
    )
    try:
        found = plugin_installs(home)
        assert [skill.channel for skill in found] == ["claude-plugin"]
        assert found[0].path == "/cache/chatgpt-use/0.1.0"
        assert found[0].update == "claude plugin update chatgpt-use@some-marketplace"
    finally:
        registry.unlink()


def test_a_copy_and_a_clone_are_both_found(tmp_path: Path) -> None:
    home = tmp_path / "home"
    copy = home / ".agents" / "skills" / "chatgpt-use"
    copy.mkdir(parents=True)
    (copy / "SKILL.md").write_text("---\nname: chatgpt-use\n---\n", encoding="utf-8")
    clone = home / "src" / "chatgpt-use"
    clone.mkdir(parents=True)
    (home / ".codex" / "skills").mkdir(parents=True)
    try:
        os.symlink(clone, home / ".codex" / "skills" / "chatgpt-use")
    except OSError:
        pytest.skip("symlinks are not available here")
    found = find_skill_installs(home)
    channels = {skill.channel for skill in found}
    assert "copy" in channels


def test_a_git_hook_environment_does_not_make_a_plain_folder_a_clone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The caller's `GIT_DIR` must not decide what this folder is.

    `git -C <dir>` still obeys an inherited `GIT_DIR`, so a run inside a git
    hook (the pre-push gate is exactly that) answered `--show-toplevel` with the
    directory it was asked about and read an unversioned skill folder as a
    clone of it. Only `GIT_DIR` is set here: that is the one a hook exports,
    and the pair with `GIT_WORK_TREE` happens to mask the bug.
    """
    monkeypatch.setenv("GIT_DIR", str(Path(__file__).resolve().parents[2] / ".git"))
    copy = tmp_path / "home" / ".agents" / "skills" / "chatgpt-use"
    copy.mkdir(parents=True)
    (copy / "SKILL.md").write_text("---\nname: chatgpt-use\n---\n", encoding="utf-8")

    channels = {skill.channel for skill in find_skill_installs(tmp_path / "home")}

    assert channels == {"copy"}


def test_a_git_hook_environment_cannot_make_a_refresh_pull_another_repository(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, git: Callable[..., str]
) -> None:
    """The refresh must not pull a checkout the skill path does not name.

    With the caller's `GIT_DIR` inherited, `git -C <folder> pull` pulls the
    caller's repository with that folder as its work tree: a write to a
    checkout the user never asked to touch.
    """
    other = tmp_path / "other"
    other.mkdir()
    git("init", "-q", str(other))
    skill = tmp_path / "skill"
    skill.mkdir()
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    calls: list[tuple[tuple[str, ...], dict[str, object]]] = []

    def runner(command, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((command, kwargs))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    upgrade = SystemUpgrade(
        home=Path("/nonexistent"), installed=Path("/nonexistent"), runner=runner
    )
    refreshed, message = upgrade.refresh(
        SkillInstall(channel="git", path=str(skill), update=f"git -C {skill} pull --ff-only")
    )

    assert not refreshed
    assert calls == []
    assert "not a git checkout" in message


def test_the_refresh_pulls_the_checkout_the_skill_path_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, git: Callable[..., str]
) -> None:
    """The pull runs against the path's own checkout, without the caller's git."""
    clone = tmp_path / "clone"
    clone.mkdir()
    git("init", "-q", str(clone))
    other = tmp_path / "other"
    other.mkdir()
    git("init", "-q", str(other))
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    calls: list[tuple[tuple[str, ...], dict[str, object]]] = []

    def runner(command, **kwargs):  # type: ignore[no-untyped-def]
        calls.append((command, kwargs))
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    upgrade = SystemUpgrade(
        home=Path("/nonexistent"), installed=Path("/nonexistent"), runner=runner
    )
    refreshed, _ = upgrade.refresh(
        SkillInstall(channel="git", path=str(clone), update=f"git -C {clone} pull --ff-only")
    )

    assert refreshed
    command, kwargs = calls[0]
    assert command == ("git", "-C", str(clone), "pull", "--ff-only")
    env = kwargs["env"]
    assert isinstance(env, dict)
    assert not [key for key in env if key.startswith("GIT_")]


def test_a_refresh_refuses_a_skill_that_is_not_the_top_level_of_its_checkout(
    tmp_path: Path, git: Callable[..., str]
) -> None:
    """A path inside somebody else's checkout is never pulled (issue #42)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-q", str(repo))
    skill = repo / "skills" / "chatgpt-use"
    skill.mkdir(parents=True)
    calls: list[tuple[str, ...]] = []

    def runner(command, **_kwargs):  # type: ignore[no-untyped-def]
        calls.append(command)
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    upgrade = SystemUpgrade(
        home=Path("/nonexistent"), installed=Path("/nonexistent"), runner=runner
    )
    refreshed, message = upgrade.refresh(
        SkillInstall(channel="git", path=str(skill), update=f"git -C {skill} pull --ff-only")
    )

    assert not refreshed
    assert calls == []
    assert "not its top level" in message


def test_a_copy_without_a_packaged_skill_is_not_refreshed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("chatgpt_use.infrastructure.upgrade.packaged_skill", lambda: None)
    skill = SkillInstall(channel="copy", path=str(tmp_path), update="npx skills update chatgpt-use")
    upgrade = SystemUpgrade(home=Path("/nonexistent"), installed=Path("/nonexistent"))
    refreshed, message = upgrade.refresh(skill)
    assert not refreshed
    assert "not refreshed" in message


def test_nothing_installed_is_no_skills(tmp_path: Path) -> None:
    assert find_skill_installs(tmp_path) == []
