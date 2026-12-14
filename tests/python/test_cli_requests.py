"""The CLI hands the application layer the values the contract froze.

Nothing here touches a browser or ChatGPT: the runtime is replaced by a stub
that only records the request it was given.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from chatgpt_use import cli
from chatgpt_use.application.requests import (
    AskRequest,
    CancelRequest,
    ChannelOptions,
    CommandRequest,
    HandoffRequest,
    McpRequest,
    RefreshRequest,
    ResumeRequest,
    ReviewRequest,
    RunRequest,
    ServeRequest,
    StatusRequest,
    WorkRequest,
)
from chatgpt_use.composition import Runtime
from chatgpt_use.domain.defaults import (
    CONNECTORS_SETTINGS_URL,
    DEFAULT_SESSION,
    WORK_MODEL,
    WORK_TIMEOUT_FLOOR,
)
from chatgpt_use.domain.enums import (
    BusyPolicy,
    CleanupScope,
    DelegationMode,
    Executor,
    PermissionMode,
)
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.models import CommandOutcome

runner = CliRunner()


def run_command(
    command: str,
    *args: str,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str] | None = None,
) -> CommandRequest:
    """Run `chatgpt-use <command>` and return the request it built."""
    captured: list[CommandRequest] = []

    async def record(request: CommandRequest) -> CommandOutcome:
        captured.append(request)
        return CommandOutcome(status=RequestStatus.completed)

    runtime = Runtime(execute=record)
    monkeypatch.setattr(cli, "build_runtime", lambda: runtime)
    result = runner.invoke(cli.app, [command, *args], env=env)
    assert result.exit_code == 0, result.output
    assert len(captured) == 1
    return captured[0]


def run_mcp(*args: str, monkeypatch: pytest.MonkeyPatch) -> McpRequest:
    """Run `chatgpt-use mcp` and return the request it built."""
    request = run_command("mcp", *args, monkeypatch=monkeypatch)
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


def test_ask_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "ask",
        "Review this",
        "--file",
        "a.py",
        "--file",
        "b.py",
        "--image",
        "shot.png",
        "--mode",
        "plan",
        "--output-schema",
        "schema.json",
        "--request-id",
        "req-1",
        "--session",
        "other-tab",
        "--timeout",
        "42",
        monkeypatch=monkeypatch,
    )
    assert isinstance(request, AskRequest)
    assert request.prompt == "Review this"
    assert request.files == ("a.py", "b.py")
    assert request.images == ("shot.png",)
    assert request.mode is DelegationMode.plan
    assert request.output_schema == Path("schema.json")
    assert request.request_id == "req-1"
    assert request.channel.session == "other-tab"
    assert request.channel.timeout == 42


def test_ask_without_a_session_uses_the_shared_window(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command("ask", "hello", monkeypatch=monkeypatch)
    assert isinstance(request, AskRequest)
    assert request.channel.session == DEFAULT_SESSION


def test_the_close_tab_flag_asks_for_the_tab_to_be_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = run_command("ask", "hello", "--close-tab", monkeypatch=monkeypatch)
    assert isinstance(request, AskRequest)
    assert request.channel.cleanup is CleanupScope.request
    assert request.channel.close_tab is True


def test_without_the_flag_every_tab_stays_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared window is somebody else's tab too: it stays open unless the
    run asks otherwise."""
    request = run_command("ask", "hello", monkeypatch=monkeypatch)
    assert isinstance(request, AskRequest)
    assert request.channel.cleanup is CleanupScope.off
    assert request.channel.close_tab is False


def test_the_server_closes_its_tab_when_it_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command("serve", "--close-tab", monkeypatch=monkeypatch)
    assert isinstance(request, ServeRequest)
    assert request.channel.cleanup is CleanupScope.shutdown


def test_a_named_session_is_remembered_as_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """A name the user chose may be shared with another process: the request
    has to remember that it was given."""
    request = run_command("ask", "hello", "--session", "other-tab", monkeypatch=monkeypatch)
    assert isinstance(request, AskRequest)
    assert request.channel.session_named is True
    assert request.channel.session == "other-tab"


def test_run_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "run",
        "Fix the bug",
        "--cwd",
        "/tmp/project",
        "--approve",
        "--max-steps",
        "7",
        "--permission-mode",
        "dangerous",
        monkeypatch=monkeypatch,
    )
    assert isinstance(request, RunRequest)
    assert request.task == "Fix the bug"
    assert request.cwd == Path("/tmp/project")
    assert request.approve is True
    assert request.max_steps == 7
    assert request.permission_mode is PermissionMode.dangerous


def test_review_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "review",
        "--base",
        "dev",
        "--focus",
        "the parser",
        "--max-steps",
        "3",
        "--keep",
        monkeypatch=monkeypatch,
    )
    assert isinstance(request, ReviewRequest)
    assert request.base == "dev"
    assert request.focus == "the parser"
    assert request.max_steps == 3
    assert request.keep is True


def test_serve_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command("serve", "--port", "9000", "--host", "0.0.0.0", monkeypatch=monkeypatch)
    assert isinstance(request, ServeRequest)
    assert request.port == 9000
    assert request.host == "0.0.0.0"


def test_the_serve_token_comes_from_the_environment_when_the_flag_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The secret does not have to sit in the process list, where every process reads it."""
    request = run_command(
        "serve",
        monkeypatch=monkeypatch,
        env={"CHATGPT_USE_SERVE_TOKEN": "from-the-environment"},
    )
    assert isinstance(request, ServeRequest)
    assert request.token == "from-the-environment"


def test_the_token_flag_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "serve",
        "--token",
        "from-the-flag",
        monkeypatch=monkeypatch,
        env={"CHATGPT_USE_SERVE_TOKEN": "from-the-environment"},
    )
    assert isinstance(request, ServeRequest)
    assert request.token == "from-the-flag"


def test_an_empty_environment_token_is_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty secret would let anyone in, so it must not count as one."""
    request = run_command(
        "serve",
        monkeypatch=monkeypatch,
        env={"CHATGPT_USE_SERVE_TOKEN": ""},
    )
    assert isinstance(request, ServeRequest)
    assert request.token is None


def test_work_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "work",
        "Ship it",
        "--retries",
        "2",
        "--loop",
        "--max-turns",
        "3",
        "--connector",
        "other",
        monkeypatch=monkeypatch,
    )
    assert isinstance(request, WorkRequest)
    assert request.task == "Ship it"
    # The flag is DEPRECATED and ignored (review P2.1): accepted so existing
    # commands still parse, and it no longer reaches the request at all. An
    # accepted-but-inert flag is only honest if the API cannot carry it.
    assert not hasattr(request, "retries")
    assert request.loop is True
    assert request.max_turns == 3
    assert request.connector == "other"


def test_work_applies_its_effective_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """`work` needs minutes per turn and a non-Pro model."""
    request = run_command("work", "Ship it", "--timeout", "10", monkeypatch=monkeypatch)
    assert isinstance(request, WorkRequest)
    assert request.channel.timeout == WORK_TIMEOUT_FLOOR
    assert request.channel.model == WORK_MODEL


def test_refresh_uses_the_connectors_settings_page_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = run_command("refresh", monkeypatch=monkeypatch)
    assert isinstance(request, RefreshRequest)
    assert request.url == CONNECTORS_SETTINGS_URL


def test_refresh_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "refresh", "--connector", "other", "--url", "https://example.com", monkeypatch=monkeypatch
    )
    assert isinstance(request, RefreshRequest)
    assert request.connector == "other"
    assert request.url == "https://example.com"


def test_handoff_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "handoff",
        "packet.json",
        "--to",
        "claude-code",
        "--cwd",
        "/tmp/project",
        "--execute",
        monkeypatch=monkeypatch,
    )
    assert isinstance(request, HandoffRequest)
    assert request.packet == "packet.json"
    assert request.to is Executor.claude_code
    assert request.cwd == Path("/tmp/project")
    assert request.execute is True


def test_status_carries_the_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command("status", "req-1", monkeypatch=monkeypatch)
    assert isinstance(request, StatusRequest)
    assert request.request_id == "req-1"


def test_resume_carries_its_arguments_into_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "resume", "req-1", "--output-schema", "schema.json", monkeypatch=monkeypatch
    )
    assert isinstance(request, ResumeRequest)
    assert request.request_id == "req-1"
    assert request.output_schema == Path("schema.json")


def test_cancel_carries_the_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command("cancel", "req-1", monkeypatch=monkeypatch)
    assert isinstance(request, CancelRequest)
    assert request.request_id == "req-1"


def test_the_channel_options_are_shared_by_every_command(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command(
        "ask",
        "hello",
        "--profile",
        "relay",
        "--project",
        "proj",
        "--busy",
        "fail",
        monkeypatch=monkeypatch,
    )
    assert isinstance(request, AskRequest)
    assert request.channel == ChannelOptions(
        profile="relay",
        session=DEFAULT_SESSION,
        project="proj",
        timeout=300,
        model=None,
        busy=BusyPolicy.fail,
    )


@pytest.mark.parametrize("request_id", ["../escape", ".hidden", "a b"])
def test_an_invalid_request_id_is_refused(request_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """`contract.json` → `receipts.id_rules`: the id becomes a file name."""
    result = runner.invoke(cli.app, ["ask", "hello", "--request-id", request_id])
    assert result.exit_code == 1
    assert "invalid request id" in result.output


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_chat_title_is_refused(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A title that is only whitespace is refused, not taken for no title."""
    captured: list[CommandRequest] = []

    async def record(request: CommandRequest) -> CommandOutcome:
        captured.append(request)
        return CommandOutcome(status=RequestStatus.completed)

    runtime = Runtime(execute=record)
    monkeypatch.setattr(cli, "build_runtime", lambda: runtime)
    result = runner.invoke(cli.app, ["review", "--chat-title", value])
    assert result.exit_code == 1, result.output
    assert "the title must not be empty" in result.output
    assert captured == [], "the run must not start"


def test_a_valid_request_id_reaches_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    request = run_command("ask", "hello", "--request-id", "req-1.2_x", monkeypatch=monkeypatch)
    assert isinstance(request, AskRequest)
    assert request.request_id == "req-1.2_x"
