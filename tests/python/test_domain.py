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
    DEFAULT_BUSY,
    DEFAULT_PROFILE,
    DEFAULT_PROJECT,
    DEFAULT_SESSION,
    DEFAULT_TIMEOUT,
    WORK_MODEL,
    WORK_TIMEOUT_FLOOR,
)
from chatgpt_use.domain.enums import Executor
from chatgpt_use.domain.errors import EXIT_CODES, AppError, ErrorKind, RequestStatus
from chatgpt_use.domain.models import (
    Receipt,
    ReceiptState,
    has_reply,
    reported_state,
    valid_request_id,
)

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
DOMAIN_PATH = Path(__file__).resolve().parents[2] / "src" / "chatgpt_use" / "domain"

#: The domain layer may not know the CLI, the application layer, the servers or
#: the browser.
#:
#: Pydantic is not on this list and is an accepted dependency of the domain:
#: ADR 0001 puts Pydantic v2 at the external boundaries, and
#: `chatgpt_use.domain.packets` holds exactly that — the payloads parsed from
#: untrusted text or from another process. The internal domain state stays
#: plain dataclasses.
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


def test_the_domain_layer_imports_no_framework_and_nothing_from_the_project() -> None:
    """The domain layer depends on no framework and on nothing of the project.

    This is the whole guarantee the architecture gives, so the test states it
    exactly: no forbidden framework is imported, and no module of
    `chatgpt_use` is imported either. Pydantic is allowed on purpose (see
    `FORBIDDEN_IMPORTS`).
    """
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


def test_the_request_id_rules_are_the_contract_rules() -> None:
    rules = CONTRACT["receipts"]["id_rules"]
    assert rules["max_length"] == 128
    assert valid_request_id("abc-123_x.y")
    assert not valid_request_id("")  # no id at all
    assert not valid_request_id("a" * 129)  # too long
    assert not valid_request_id(".hidden")  # must not start with a dot
    assert not valid_request_id("../escape")  # the id becomes a file name
    assert not valid_request_id("a b")  # outside the alphabet


def test_a_receipt_keeps_its_own_fields() -> None:
    """The extension fields must not overwrite the typed ones."""
    receipt = Receipt(
        request_id="req-1",
        state=ReceiptState.accepted,
        extra={"owner": "mcp", "state": "failed"},
    )
    payload = receipt.to_json()
    assert payload["state"] == "accepted"
    assert payload["request_id"] == "req-1"
    assert payload["owner"] == "mcp"


def test_the_channel_defaults_are_shared_with_the_cli() -> None:
    """The parser and the request dataclass must not drift apart."""
    defaults = {
        "profile": DEFAULT_PROFILE,
        "project": DEFAULT_PROJECT,
        "timeout": DEFAULT_TIMEOUT,
        "busy": DEFAULT_BUSY,
    }
    channel = ChannelOptions()
    for name, value in defaults.items():
        assert getattr(channel, name) == value, name
    for command in CONTRACT["cli"]["commands"]:
        ids = {arg["id"] for arg in command["args"]}
        if "session" not in ids:
            continue  # not a channel command
        for arg in command["args"]:
            if arg["id"] in defaults:
                assert arg["default"] == str(defaults[arg["id"]]), f"{command['name']} {arg['id']}"


def test_the_reported_states_are_the_contract_states() -> None:
    """`contract.json` → `receipts.states`: the table, row by row.

    A row with a note is the one about a receipt that recorded a reply: the
    request completed, whatever the state of the receipt says now.
    """
    for entry in CONTRACT["receipts"]["states"]:
        receipt = Receipt(
            request_id="pr-42",
            state=ReceiptState(entry["receipt_state"]),
            outcome="completed" if entry.get("note") else None,
        )
        assert reported_state(receipt, bool(entry["owner_alive"])) == entry["reported_state"], entry


def test_a_reply_is_an_outcome_not_a_state() -> None:
    """The Rust reference (`src/receipt.rs`) names three outcomes that record
    a reply: the turn produced an answer, whatever the state says now.

    Every other status is not a reply — `schema_error` included: the answer
    was there, it just did not fit the schema.
    """
    for outcome in ("completed", "schema_violation", "unparseable"):
        receipt = Receipt(request_id="pr-42", state=ReceiptState.accepted, outcome=outcome)
        assert has_reply(receipt), outcome
        assert reported_state(receipt, False) == "completed", outcome
    for outcome in ("failed", "incomplete", "unavailable", "schema_error", None):
        receipt = Receipt(request_id="pr-42", state=ReceiptState.accepted, outcome=outcome)
        assert not has_reply(receipt), outcome
        assert reported_state(receipt, False) == "submission_unknown", outcome


def test_a_dead_owner_is_never_read_as_not_sent() -> None:
    """A dead owner that never recorded a submission is `submission_unknown`,
    not permission to resend."""
    receipt = Receipt(request_id="pr-42", state=ReceiptState.accepted)
    assert reported_state(receipt, True) == "running"
    assert reported_state(receipt, False) == "submission_unknown"
    receipt = Receipt(request_id="pr-42", state=ReceiptState.submitted)
    assert reported_state(receipt, False) == "detached"
    receipt = Receipt(request_id="pr-42", state=ReceiptState.completed)
    assert reported_state(receipt, False) == "completed"
