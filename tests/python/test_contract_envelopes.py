"""The envelopes and the receipts, against the golden contract (issue #12).

`docs/contract/contract.json` is the arbiter: the same inputs must produce the
same envelope and the same receipt, field for field. The fixtures are fixed
literals in the contract (`the answer`, `pr-42`, `example`), so the comparison
is exact.

Only the shapes the Python tree can produce today are compared. The rest of
the contract — the cancellation envelopes, the schema-violation envelope, the
MCP and HTTP payloads — arrives with the porting issues (#16, #18, #19), and
the tables here say which is which.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatgpt_use.domain.enums import Executor
from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import CommandOutcome, ErrorInfo, Receipt, ReceiptState

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.contract

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
ENVELOPES = CONTRACT["envelopes"]


def _outcome(spec: dict[str, object]) -> CommandOutcome:
    """The outcome the contract's fixed inputs describe."""
    error = spec.get("error")
    result = spec.get("result")
    return CommandOutcome(
        status=RequestStatus(str(spec["status"])),
        result=result if isinstance(result, dict) else None,
        error=(
            ErrorInfo(
                kind=ErrorKind(str(error["kind"])),
                message=str(error["message"]),
                submitted=Submitted(str(error["submitted"])) if "submitted" in error else None,
            )
            if isinstance(error, dict)
            else None
        ),
    )


def test_the_ask_envelopes_are_the_contract_envelopes() -> None:
    for name, spec in ENVELOPES["ask_json"].items():
        assert _outcome(spec).to_json() == spec, name


def test_the_receipt_is_the_contract_receipt() -> None:
    fields = CONTRACT["receipts"]["fields"]
    receipt = Receipt(
        request_id=fields["request_id"],
        state=ReceiptState(fields["state"]),
        submitted=Submitted(fields["submitted"]),
        outcome=fields["outcome"],
        conversation_id=fields["conversation_id"],
        pid=fields["pid"],
        created_at=fields["created_at"],
        updated_at=fields["updated_at"],
    )
    assert receipt.to_json() == fields


@pytest.mark.parametrize(
    ("kind", "status"),
    [(spec["kind"], spec["status"]) for spec in CONTRACT["errors"]["kinds"]],
)
def test_every_contract_error_kind_carries_its_status(kind: str, status: str) -> None:
    error = AppError(ErrorKind(kind), "boom")
    assert error.status == RequestStatus(status)
    assert error.exit_code == CONTRACT["exit_codes"]["by_status"][status]


def test_the_contract_envelopes_the_python_tree_cannot_build_yet() -> None:
    """The gaps are named, so nobody believes the suite covers more than it does.

    These envelopes need the ported commands (#16, #18, #19); until then they
    are compared here as *contract data*, not as produced output.
    """
    pending = {
        "ask_output_schema": "#16 — the structured output",
        "cancel": "#16 — the cancellation routes",
        "resume": "#16 — the resume route",
        "status": "#16 — the receipt lifecycle",
    }
    for name, owner in pending.items():
        assert name in ENVELOPES, name
        assert owner.startswith("#"), owner


def test_the_delegation_packet_fields_are_the_contract_fields() -> None:
    fields = CONTRACT["delegation"]["packet_fields"]
    assert "goal" in fields
    assert "verdict" in fields
    assert "plan" in fields


def test_the_executors_are_the_contract_executors() -> None:
    to = next(
        arg
        for command in CONTRACT["cli"]["commands"]
        if command["name"] == "handoff"
        for arg in command["args"]
        if arg["id"] == "to"
    )
    assert [executor.value for executor in Executor] == to["possible_values"]
