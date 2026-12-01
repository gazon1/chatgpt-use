"""What the suite decides of the contract, and who owns the rest (issue #12).

`docs/contract/contract.json` is the inventory of the public contract (issue
#13). Every part of it is either decided by a test in this tree, or owned by an
issue that has not landed yet. This file is that map, and the tests at the
bottom keep it honest: a new part of the contract fails the suite until
someone says who decides it.

The map is the answer to the acceptance criterion "the pytest suite covers all
public contracts listed in the migration contract inventory": the suite covers
what it says it covers, and the rest is named, with its owner.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from chatgpt_use.domain.enums import DelegationMode
from chatgpt_use.domain.errors import Submitted
from chatgpt_use.domain.models import ReceiptState, valid_request_id
from chatgpt_use.domain.packets import DelegationPacket, DelegationVerdict

ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = ROOT / "docs" / "contract" / "contract.json"
RUST_CONTRACT_PATH = ROOT / "src" / "contract.rs"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))

#: The parts of the contract the Python suite decides today, and the file that
#: decides them. A key may be a node of the contract tree: it covers every leaf
#: below it.
COVERED = {
    "cli.about": "test_cli_contract.py",
    "cli.commands": "test_cli_contract.py",
    "cli.name": "test_contract_coverage.py",
    "cli.version": "test_cli_contract.py",
    "contract_version": "test_contract_coverage.py",
    "delegation.modes": "test_contract_coverage.py",
    "delegation.packet_fields": "test_contract_coverage.py, test_property_domain.py",
    "delegation.verdicts": "test_contract_coverage.py",
    "envelopes.ask_json": "test_contract_envelopes.py",
    "errors.kinds": "test_contract_envelopes.py",
    "errors.submitted": "test_contract_coverage.py",
    "exit_codes.by_status": "test_domain.py",
    "exit_codes.reserved": "test_domain.py",
    "package.name": "test_contract_coverage.py",
    "package.version": "test_cli_contract.py",
    "paths.auth": "test_paths.py",
    "paths.home": "test_paths.py",
    "paths.ledger": "test_paths.py",
    "paths.projects": "test_paths.py",
    "paths.receipts": "test_paths.py",
    "paths.state_dir": "test_paths.py",
    "paths.surface_lock": "test_paths.py",
    "paths.throttle": "test_paths.py",
    "paths.update_check_cache": "test_paths.py",
    "receipts.fields": "test_contract_envelopes.py",
    "receipts.id_rules": "test_contract_coverage.py, test_property_domain.py",
}

#: The parts that need a command that has not been ported yet, and the issue
#: that owns them.
PENDING = {
    "delegation.packet": "#15 — the packet parser",
    "delegation.prompts": "#15 — the prompt builder",
    "delegation.rules": "#15 — the packet parser",
    "envelopes.ask_output_schema": "#16 — the structured output",
    "envelopes.cancel": "#16 — the cancellation routes",
    "envelopes.resume": "#16 — the resume route",
    "envelopes.status": "#16 — the receipt lifecycle",
    "environment": "#15 — the runtime environment",
    "mcp": "#18 — the MCP servers",
    "oauth": "#16 — the auth store",
    "output": "#16 — the per-command output shapes",
    "paths.cancel_marker": "#16 — the cancellation routes",
    "receipts.may_send_rule": "#16 — the receipt store",
    "receipts.states": "#16 — the reported-state table",
    "receipts.submission_semantics": "#16 — the receipt store",
    "serve": "#19 — the Anthropic-compatible endpoint",
    "tools": "#17 — the tool families",
}

#: The leaves that are prose about the contract, not behavior.
PROSE = {"note", "notes"}


def _leaves(node: object, prefix: str = "") -> list[str]:
    """Every leaf of the contract tree, as a dotted path."""
    if isinstance(node, dict):
        paths: list[str] = []
        for key, value in node.items():
            paths.extend(_leaves(value, f"{prefix}{key}."))
        return paths
    return [prefix.rstrip(".")]


def _nodes() -> set[str]:
    """Every node of the contract tree, as a dotted path."""
    nodes: set[str] = set()
    for leaf in _leaves(CONTRACT):
        parts = leaf.split(".")
        for index in range(1, len(parts) + 1):
            nodes.add(".".join(parts[:index]))
    return nodes


def _covers(key: str, leaf: str) -> bool:
    """Does `key` decide (or own) `leaf`?"""
    return leaf == key or leaf.startswith(f"{key}.")


def test_every_part_of_the_contract_is_decided_or_owned() -> None:
    for leaf in _leaves(CONTRACT):
        if leaf.rsplit(".", 1)[-1] in PROSE:
            continue
        decided = any(_covers(key, leaf) for key in COVERED)
        owned = any(_covers(key, leaf) for key in PENDING)
        assert decided or owned, f"{leaf} is neither decided by a test nor owned by an issue"


def test_the_map_does_not_contradict_itself() -> None:
    """A part cannot be decided by a test and owned by an issue at once."""
    for covered in COVERED:
        for pending in PENDING:
            assert not _covers(pending, covered), f"{covered} is also owned: {pending}"
            assert not _covers(covered, pending), f"{pending} is also decided: {covered}"


def test_the_map_names_nothing_the_contract_does_not_have() -> None:
    nodes = _nodes()
    for key in (*COVERED, *PENDING):
        assert key in nodes, key


def test_every_pending_part_names_the_issue_that_owns_it() -> None:
    for key, owner in PENDING.items():
        assert owner.startswith("#"), key


def test_the_cli_and_the_package_are_the_contract_names() -> None:
    assert CONTRACT["cli"]["name"] == CONTRACT["package"]["name"] == "chatgpt-use"


def test_the_contract_version_is_the_one_the_rust_code_declares() -> None:
    """The JSON inventory and the Rust source must bump together."""
    source = RUST_CONTRACT_PATH.read_text(encoding="utf-8")
    declared = re.search(r"CONTRACT_VERSION:\s*u32\s*=\s*(\d+)", source)
    assert declared is not None, "src/contract.rs does not declare CONTRACT_VERSION"
    assert CONTRACT["contract_version"] == int(declared.group(1))


def test_the_delegation_modes_are_the_contract_modes() -> None:
    assert [mode.value for mode in DelegationMode] == CONTRACT["delegation"]["modes"]


def test_the_delegation_verdicts_are_the_contract_verdicts() -> None:
    assert [verdict.value for verdict in DelegationVerdict] == CONTRACT["delegation"]["verdicts"]


def test_the_packet_carries_exactly_the_contract_fields() -> None:
    assert set(DelegationPacket.model_fields) == set(CONTRACT["delegation"]["packet_fields"])


def test_the_submitted_values_are_the_contract_values() -> None:
    assert [submitted.value for submitted in Submitted] == CONTRACT["errors"]["submitted"]


def test_the_receipt_states_are_the_contract_states() -> None:
    """The receipt states the contract names are the ones the domain knows."""
    contract_states = {entry["receipt_state"] for entry in CONTRACT["receipts"]["states"]}
    assert {state.value for state in ReceiptState} == contract_states


def test_the_request_id_length_is_the_contract_length() -> None:
    rules = CONTRACT["receipts"]["id_rules"]
    assert valid_request_id("a" * rules["max_length"])
    assert not valid_request_id("a" * (rules["max_length"] + 1))
    assert not valid_request_id(rules["must_not_start_with"] + "a")
