"""The domain layer: the contract's error taxonomy, the exit codes, the layer
boundaries and the runtime defaults.

Nothing here touches a browser or ChatGPT.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

from chatgpt_use.application.requests import (
    AskRequest,
    ChannelOptions,
    RefreshRequest,
    WorkRequest,
)
from chatgpt_use.domain.defaults import (
    CONNECTORS_SETTINGS_URL,
    DEFAULT_SESSION,
    WORK_MODEL,
    WORK_TIMEOUT_FLOOR,
)
from chatgpt_use.domain.enums import Executor
from chatgpt_use.domain.errors import EXIT_CODES, AppError, ErrorKind, RequestStatus

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
DOMAIN_PATH = Path(__file__).resolve().parents[2] / "src" / "chatgpt_use" / "domain"

#: The domain layer may not know the CLI, the application layer, the servers or
#: the browser.
FORBIDDEN_IMPORTS = ("typer", "litestar", "mcp", "playwright", "selenium", "chrome_use")


def test_exit_codes_are_the_contract_exit_codes() -> None:
    by_status = CONTRACT["exit_codes"]["by_status"]
    assert {status.value: code for status, code in EXIT_CODES.items()} == by_status


def test_every_contract_kind_has_its_status() -> None:
    for spec in CONTRACT["errors"]["kinds"]:
        error = AppError(ErrorKind(spec["kind"]), "boom")
        assert error.status == RequestStatus(spec["status"]), spec["kind"]
        assert error.exit_code == by_status(spec["status"])


def by_status(status: str) -> int:
    return CONTRACT["exit_codes"]["by_status"][status]


def test_an_unknown_kind_falls_back_to_failed() -> None:
    error = AppError(ErrorKind.error, "boom")
    assert error.status is RequestStatus.failed
    assert error.exit_code == by_status("failed")


def test_the_domain_layer_imports_nothing_from_the_outside() -> None:
    for path in sorted(DOMAIN_PATH.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                root = name.split(".")[0]
                assert root not in FORBIDDEN_IMPORTS, f"{path.name} imports {name}"
                assert not name.startswith("chatgpt_use"), f"{path.name} imports {name}"


def test_the_session_default_is_the_shared_window() -> None:
    assert ChannelOptions().session == DEFAULT_SESSION
    assert ChannelOptions(session="other").session == "other"


def test_work_raises_the_timeout_floor_and_picks_the_model() -> None:
    request = WorkRequest(task="ship it")
    assert request.channel.timeout == WORK_TIMEOUT_FLOOR
    assert request.channel.model == WORK_MODEL
    # An explicit, larger timeout and an explicit model win.
    request = WorkRequest(task="ship it", channel=ChannelOptions(timeout=3600, model="pro"))
    assert request.channel.timeout == 3600
    assert request.channel.model == "pro"


def test_refresh_opens_the_connectors_settings_page() -> None:
    assert RefreshRequest().url == CONNECTORS_SETTINGS_URL
    assert RefreshRequest(url="https://example.test").url == "https://example.test"


def test_the_executor_choices_are_the_contract_ones() -> None:
    contract = next(
        command for command in CONTRACT["cli"]["commands"] if command["name"] == "handoff"
    )
    to = next(arg for arg in contract["args"] if arg["id"] == "to")
    assert [executor.value for executor in Executor] == to["possible_values"]


def test_ask_carries_the_parsed_values() -> None:
    request = AskRequest(prompt="hello", files=("a.txt",))
    assert request.command == "ask"
    assert request.files == ("a.txt",)
    assert request.channel.session == DEFAULT_SESSION
