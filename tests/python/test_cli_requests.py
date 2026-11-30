"""The CLI hands the application layer the values the contract froze.

Nothing here touches a browser or ChatGPT: the runtime is replaced by a stub
that only records the request it was given.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from chatgpt_use import cli
from chatgpt_use.application.requests import CommandRequest, McpRequest
from chatgpt_use.composition import Runtime
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.models import CommandOutcome
from chatgpt_use.infrastructure.paths import Paths

runner = CliRunner()


def run_mcp(*args: str, monkeypatch: pytest.MonkeyPatch) -> McpRequest:
    """Run `chatgpt-use mcp` and return the request it built."""
    captured: list[CommandRequest] = []

    def record(request: CommandRequest) -> CommandOutcome:
        captured.append(request)
        return CommandOutcome(status=RequestStatus.completed)

    runtime = Runtime(paths=Paths.from_environment(), execute=record)
    monkeypatch.setattr(cli, "build_runtime", lambda: runtime)
    result = runner.invoke(cli.app, ["mcp", *args])
    assert result.exit_code == 0, result.output
    assert len(captured) == 1
    request = captured[0]
    assert isinstance(request, McpRequest)
    return request


def test_skills_dir_absent_keeps_the_default_root(monkeypatch: pytest.MonkeyPatch) -> None:
    skills_dir = run_mcp(monkeypatch=monkeypatch).skills_dir
    assert skills_dir.path is None
    assert skills_dir.disabled is False


def test_an_empty_skills_dir_disables_skill_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    skills_dir = run_mcp("--skills-dir", "", monkeypatch=monkeypatch).skills_dir
    assert skills_dir.disabled is True
    assert skills_dir.path is None


def test_a_skills_dir_path_is_the_root_to_expose(monkeypatch: pytest.MonkeyPatch) -> None:
    skills_dir = run_mcp("--skills-dir", "/opt/skills", monkeypatch=monkeypatch).skills_dir
    assert skills_dir.path == Path("/opt/skills")
    assert skills_dir.disabled is False


@pytest.mark.parametrize("value", ["", " "])
def test_an_empty_value_never_becomes_the_current_directory(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty value must not collapse into `Path(".")`: that would point
    skill discovery at the working directory instead of disabling it."""
    skills_dir = run_mcp("--skills-dir", value, monkeypatch=monkeypatch).skills_dir
    assert skills_dir.path != Path(".")


def test_an_explicit_current_directory_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    """`.` is a deliberate root, not the empty string of a disabled discovery."""
    skills_dir = run_mcp("--skills-dir", ".", monkeypatch=monkeypatch).skills_dir
    assert skills_dir.path == Path(".")
    assert skills_dir.disabled is False
