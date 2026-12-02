"""The delegation prompts and the packet parser (issue #17).

`docs/contract/contract.json` → `delegation` fixes the exact prompt per mode,
the packet fields, the verdicts, and the parser's tolerance rules. These tests
decide them against the contract file, so a wording change is a deliberate
change to the contract, not a silent drift.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatgpt_use.application import delegation
from chatgpt_use.domain.enums import DelegationMode
from chatgpt_use.domain.packets import DelegationVerdict

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
DELEGATION = CONTRACT["delegation"]


# -- prompts -----------------------------------------------------------------


def test_every_mode_prompt_is_the_contract_prompt() -> None:
    """The prompt is the wire: an external executor compares it."""
    for mode in DelegationMode:
        built = delegation.build_prompt(mode, "Add a --json flag to the status command.")
        assert built == DELEGATION["prompts"][mode.value], mode.value


def test_the_context_block_is_added_only_when_there_is_context() -> None:
    without = delegation.build_prompt(DelegationMode.plan, "task", "")
    with_context = delegation.build_prompt(DelegationMode.plan, "task", "some context")
    assert "Gathered context" not in without
    assert "## Gathered context (read-only; produced by the local controller)" in with_context
    assert "some context" in with_context


def test_whitespace_only_context_is_no_context() -> None:
    assert delegation.build_prompt(DelegationMode.plan, "t", "   \n ") == (
        DELEGATION["prompts"]["plan"].replace("Add a --json flag to the status command.", "t")
    )


def test_ask_mode_asks_for_plain_text_not_a_packet() -> None:
    prompt = delegation.build_prompt(DelegationMode.ask, "q")
    assert "Do NOT output a JSON block" in prompt


# -- packets -----------------------------------------------------------------


def test_the_sample_packet_is_the_contract_packet() -> None:
    packet = delegation.parse_packet(json.dumps(DELEGATION["packet"]))
    assert packet.model_dump(mode="json") == DELEGATION["packet"]


def test_the_packet_carries_the_contract_fields() -> None:
    packet = delegation.parse_packet(json.dumps(DELEGATION["packet"]))
    assert set(packet.model_dump(mode="json")) == set(DELEGATION["packet_fields"])


def test_the_verdicts_are_the_contract_verdicts() -> None:
    assert [verdict.value for verdict in DelegationVerdict] == DELEGATION["verdicts"]


def test_the_parser_tolerates_prose_around_a_fenced_block() -> None:
    reply = (
        "Sure! Here is the plan:\n\n```json\n"
        + json.dumps(DELEGATION["packet"])
        + "\n```\n\nThanks."
    )
    assert delegation.parse_packet(reply).goal == DELEGATION["packet"]["goal"]


def test_the_parser_reads_a_bare_balanced_object() -> None:
    reply = "The answer follows. " + json.dumps(DELEGATION["packet"]) + " That is all."
    assert delegation.parse_packet(reply).verdict is DelegationVerdict.proceed


def test_a_brace_inside_a_string_does_not_end_the_object() -> None:
    packet = dict(DELEGATION["packet"], goal="format the {thing} nicely")
    assert delegation.parse_packet(json.dumps(packet)).goal == "format the {thing} nicely"


def test_a_broken_span_does_not_hide_a_later_valid_one() -> None:
    """Sibling spans are candidates: a malformed object is skipped."""
    reply = '{"broken": nope} then {"goal": "the real one", "verdict": "proceed"}'
    assert delegation.parse_packet(reply).goal == "the real one"


def test_an_empty_goal_is_refused() -> None:
    packet = dict(DELEGATION["packet"], goal="   ")
    with pytest.raises(ValueError, match="`goal` field is empty"):
        delegation.parse_packet(json.dumps(packet))


def test_a_reply_without_a_packet_is_refused() -> None:
    with pytest.raises(ValueError, match="no JSON object"):
        delegation.parse_packet("I cannot help with that.")


def test_a_missing_goal_is_refused() -> None:
    with pytest.raises(ValueError, match="invalid packet"):
        delegation.parse_packet('{"summary": ["only a summary"]}')


def test_the_optional_lists_default_to_empty() -> None:
    """`goal` and `verdict` are the required pair; the lists default empty."""
    packet = delegation.parse_packet('{"goal": "a goal", "verdict": "proceed"}')
    assert list(packet.summary) == []
    assert list(packet.plan) == []
    assert packet.verdict is DelegationVerdict.proceed


def test_a_missing_verdict_is_refused() -> None:
    """`verdict` is required by the reference, not defaulted."""
    with pytest.raises(ValueError, match="invalid packet"):
        delegation.parse_packet('{"goal": "a goal"}')


# -- rendering ---------------------------------------------------------------


def test_the_json_rendering_round_trips() -> None:
    packet = delegation.parse_packet(json.dumps(DELEGATION["packet"]))
    assert json.loads(delegation.render_packet_json(packet)) == DELEGATION["packet"]


def test_the_instruction_has_the_sections_the_executor_reads() -> None:
    packet = delegation.parse_packet(json.dumps(DELEGATION["packet"]))
    instruction = delegation.render_instruction(packet)
    assert instruction.startswith("GOAL\n")
    for section in ("SUMMARY", "PLAN", "ACCEPTANCE CRITERIA", "TESTS TO RUN", "DO NOT:"):
        assert section in instruction


def test_an_empty_packet_renders_only_the_goal() -> None:
    packet = delegation.parse_packet('{"goal": "just the goal", "verdict": "proceed"}')
    assert delegation.render_instruction(packet) == "GOAL\njust the goal"
