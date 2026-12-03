"""The application requests default to what the contract says.

The CLI parses and the application layer receives typed values, so a command's
defaults live in two places: the Typer options and the request dataclass. Both
read the same constants now, and this test pins the result to
`docs/contract/contract.json` — the arbiter of the CLI surface.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.application import requests as reqs

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
CONTRACT_COMMANDS = {command["name"]: command for command in CONTRACT["cli"]["commands"]}

#: The request class of every command.
REQUESTS: dict[str, type[reqs.CommandRequest]] = {
    "agent-mcp": reqs.AgentMcpRequest,
    "ask": reqs.AskRequest,
    "cancel": reqs.CancelRequest,
    "handoff": reqs.HandoffRequest,
    "init": reqs.InitRequest,
    "mcp": reqs.McpRequest,
    "refresh": reqs.RefreshRequest,
    "resume": reqs.ResumeRequest,
    "review": reqs.ReviewRequest,
    "run": reqs.RunRequest,
    "serve": reqs.ServeRequest,
    "status": reqs.StatusRequest,
    "upgrade": reqs.UpgradeRequest,
    "work": reqs.WorkRequest,
}

#: The values the contract names differently in the request dataclasses.
RENAMED = {"ask": {"json": "json_output"}, "upgrade": {"json": "json_output"}}


#: The options a request cannot default: the contract has no default for them.
#: Contract options with no field in a request, and why.
#:
#: `retries` is DEPRECATED and ignored (review P2.1): the CLI accepts it so
#: existing commands still parse, and the application API deliberately cannot
#: carry it — a value nothing reads is worse than no value. `files`, `images`
#: and `skills_dir` are context the request holds elsewhere.
SKIPPED = ("files", "images", "skills_dir", "retries")

#: The values a request needs to be built.
REQUIRED: dict[str, dict[str, Any]] = {
    "ask": {"prompt": "hello"},
    "cancel": {"request_id": "r"},
    "handoff": {"packet": "p", "to": reqs.Executor.codex},
    "resume": {"request_id": "r"},
    "run": {"task": "do it"},
    "status": {"request_id": "r"},
    "work": {"task": "do it"},
}


def _contract_args(command: str) -> dict[str, dict[str, Any]]:
    return {spec["id"]: spec for spec in CONTRACT_COMMANDS[command]["args"]}


def _expected(spec: dict[str, Any]) -> Any:
    """What the contract says applies when the flag is omitted."""
    effective = spec.get("effective_default")
    if effective is not None and effective.get("value") is not None:
        return effective["value"]
    default = spec.get("default")
    if default is None:
        return None
    if default in ("true", "false"):
        return default == "true"
    return default


def _actual(value: Any) -> Any:
    """The request value in the same shape as the contract's."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    if isinstance(value, str | int | float):
        return str(value)
    return str(value.value) if hasattr(value, "value") else str(value)


def _read(request: Any, path: str) -> Any:
    for part in path.split("."):
        request = getattr(request, part)
    return request


def _path_for(request: Any, option: str) -> str:
    """Where the option lives: on the request itself, or on its channel."""
    if hasattr(request, option):
        return option
    return f"channel.{option}"


@pytest.mark.parametrize("command", sorted(REQUESTS))
def test_the_request_defaults_are_the_contract_defaults(command: str) -> None:
    request = REQUESTS[command](**REQUIRED.get(command, {}))
    renamed = RENAMED.get(command, {})
    for option, spec in _contract_args(command).items():
        if spec["required"] or option in SKIPPED:
            continue
        path = renamed[option] if option in renamed else _path_for(request, option)
        assert _actual(_read(request, path)) == _expected(spec), f"{command}: {option}"


def test_every_contract_command_has_a_request() -> None:
    assert set(REQUESTS) == set(CONTRACT_COMMANDS)


def test_a_default_applies_when_the_flag_is_omitted_not_when_it_is_empty() -> None:
    """Rust's `Option::or_else` keeps `Some("")`, so an explicitly empty value
    survives: the `effective_default` is what applies "when the flag is
    omitted"."""
    assert reqs.WorkRequest(task="t").channel.model == "instant"
    assert reqs.WorkRequest(task="t", channel=reqs.ChannelOptions(model="")).channel.model == ""
    assert reqs.RefreshRequest().url == "https://chatgpt.com/#settings/Connectors"
    assert reqs.RefreshRequest(url="").url == ""
