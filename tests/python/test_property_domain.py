"""The domain invariants, as properties (issue #12).

The unit tests pin single values; these state the rules that must hold for
*every* value: a request id is a file name, an error kind is a status and an
exit code, a receipt keeps its own fields, an envelope has the contract's
shape.

Three guarantees live here, and they are not the same one:

* **A domain invariant** — a rule of the domain itself: an accepted id is
  never a path, a status carries the exit code the contract gives it.
* **Serialization correctness** — what goes into a payload comes out of it.
  It says nothing about whether the combination is a valid one.
* **Compatibility with the frozen Rust contract** — the shapes of
  `contract.json` itself: `tests/python/test_contract_envelopes.py` decides
  those, against the same inventory the Rust code reads.

Everything here is pure: no browser, no filesystem, no network.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from chatgpt_use.application.requests import ChannelOptions, WorkRequest
from chatgpt_use.domain.defaults import WORK_MODEL, WORK_TIMEOUT_FLOOR
from chatgpt_use.domain.errors import (
    EXIT_CODES,
    AppError,
    ErrorKind,
    RequestStatus,
    Submitted,
)
from chatgpt_use.domain.models import (
    CommandOutcome,
    ErrorInfo,
    Receipt,
    ReceiptState,
    can_transition,
    may_send,
    merge_submitted,
    reported_state,
    valid_request_id,
)
from chatgpt_use.domain.packets import (
    DelegationPacket,
    DelegationVerdict,
    PlanStep,
    ToolResult,
    ToolSpec,
)

CONTRACT_PATH = Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json"
CONTRACT = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
CONTRACT_EXIT_CODES: dict[str, int] = CONTRACT["exit_codes"]["by_status"]

#: `contract.json` → `receipts.id_rules`: the alphabet of a request id, and
#: the rule that it must not start with a dot.
ID_ALPHABET = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-",
    min_size=1,
    max_size=128,
).filter(lambda text: not text.startswith("."))

#: A JSON value, so that the extra fields of a receipt stay serializable.
JSON_VALUE = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(),
    lambda children: st.lists(children) | st.dictionaries(st.text(), children),
    max_leaves=10,
)


@given(ID_ALPHABET)
def test_an_id_of_the_contract_alphabet_is_accepted(request_id: str) -> None:
    """Domain invariant: the contract's alphabet is accepted."""
    assert valid_request_id(request_id)


@given(ID_ALPHABET)
def test_an_accepted_id_is_never_a_path(request_id: str) -> None:
    """Domain invariant: an accepted id can never name a file outside the tree."""
    """The id becomes a file name, so it must stay inside the requests dir."""
    assert valid_request_id(request_id)
    assert "/" not in request_id
    assert "\\" not in request_id
    assert not request_id.startswith(".")
    assert 0 < len(request_id) <= 128


@given(st.text(min_size=1, max_size=200))
def test_only_the_contract_alphabet_is_accepted(text: str) -> None:
    """Domain invariant: nothing outside the contract's alphabet is accepted."""
    if valid_request_id(text):
        assert all(char.isascii() and (char.isalnum() or char in "._-") for char in text)


@given(st.integers(min_value=1, max_value=200))
def test_the_length_rule_is_the_contract_length_rule(length: int) -> None:
    """Compatibility: the length is the one the contract fixes."""
    """The id may be exactly 128 characters long, and not one more."""
    request_id = "a" * length
    assert valid_request_id(request_id) is (length <= 128)


@given(st.text(alphabet="aä中0.-_", min_size=1, max_size=20))
def test_a_non_ascii_id_is_refused(text: str) -> None:
    """Domain invariant: an id is ascii, so it is the same file everywhere."""
    """The alphabet is ASCII: a letter with an accent is not a letter here."""
    if any(not char.isascii() for char in text):
        assert not valid_request_id(text)


@given(st.lists(st.sampled_from(list(ErrorKind)), min_size=1, max_size=5))
def test_every_error_kind_is_a_status_and_an_exit_code(kinds: list[ErrorKind]) -> None:
    """The kind names the failure; the status and the exit code follow."""
    for kind in kinds:
        error = AppError(kind, "boom")
        assert str(error.kind) == kind.value
        assert error.status in RequestStatus
        assert CONTRACT_EXIT_CODES[str(error.status)] == error.exit_code
        assert error.exit_code == EXIT_CODES[error.status]


@given(st.sampled_from(list(ErrorKind)), st.text())
def test_the_message_is_kept_verbatim(kind: ErrorKind, message: str) -> None:
    """Serialization: the message is carried, not rewritten."""
    error = AppError(kind, message)
    assert error.message == message
    assert str(error) == message


@given(st.sampled_from(list(ErrorKind)), st.sampled_from(list(Submitted)))
def test_the_submission_is_kept_verbatim(kind: ErrorKind, submitted: Submitted) -> None:
    """Serialization: the submission is carried, not guessed."""
    error = AppError(kind, "boom", submitted=submitted)
    assert error.submitted is submitted


@given(
    st.sampled_from(list(RequestStatus)),
    st.dictionaries(st.text(min_size=1), JSON_VALUE, max_size=5),
)
def test_an_envelope_carries_the_status_and_its_result(
    status: RequestStatus, result: dict[str, object]
) -> None:
    """Serialization: the envelope carries the status and the result it was
    built with. It does not claim that the pair is a valid one — the
    contract's own envelope shapes are decided in
    `tests/python/test_contract_envelopes.py`.
    """
    outcome = CommandOutcome(status=status, result=result)
    payload = outcome.to_json()
    assert payload["status"] == str(status)
    assert payload["result"] == result
    assert "error" not in payload
    assert outcome.exit_code == CONTRACT_EXIT_CODES[str(status)]


@given(st.sampled_from(list(ErrorKind)), st.text())
def test_an_error_object_is_never_empty(kind: ErrorKind, message: str) -> None:
    """Serialization: an error keeps its kind and its message."""
    info = ErrorInfo(kind=kind, message=message)
    payload = info.to_json()
    assert payload["kind"] == kind.value
    assert payload["message"] == message
    json.dumps(payload)  # the envelope is JSON


#: The typed fields of a receipt: the extension may carry any name, and these
#: are the names it may not take over.
TYPED_RECEIPT_FIELDS = (
    "request_id",
    "state",
    "submitted",
    "outcome",
    "conversation_id",
    "pid",
    "error",
    "created_at",
    "updated_at",
)


@given(
    st.sampled_from(list(ReceiptState)),
    st.dictionaries(st.text(min_size=1), JSON_VALUE, max_size=5),
    st.dictionaries(st.sampled_from(TYPED_RECEIPT_FIELDS), JSON_VALUE, max_size=3),
)
def test_a_receipt_keeps_its_own_fields(
    state: ReceiptState, extra: dict[str, object], shadowed: dict[str, object]
) -> None:
    """The extension fields add to the typed ones; they never overwrite them."""
    receipt = Receipt(request_id="pr-42", state=state, extra={**extra, **shadowed})
    payload = receipt.to_json()
    typed = {
        "request_id": "pr-42",
        "state": str(state),
        "submitted": "no",
        "outcome": None,
        "conversation_id": None,
        "pid": 0,
        "error": None,
        "created_at": 0,
        "updated_at": 0,
    }
    for key, value in typed.items():
        assert payload[key] == value
    for key, value in receipt.extra.items():
        if key in typed:
            # The extension never overwrites a typed field.
            assert payload[key] == typed[key]
        else:
            assert payload[key] == value
    json.dumps(payload)


@given(
    st.sampled_from(list(RequestStatus)),
    st.text(min_size=1, max_size=40),
    st.text(min_size=1, max_size=40),
    st.text(max_size=80),
)
def test_an_envelope_carries_the_ids_and_the_text(
    status: RequestStatus, request_id: str, conversation_id: str, text: str
) -> None:
    """Serialization: the envelope names the request, the conversation and the reply."""
    """The envelope names the request, the conversation and the reply."""
    outcome = CommandOutcome(
        status=status,
        request_id=request_id,
        conversation_id=conversation_id,
        text=text,
    )
    payload = outcome.to_json()
    assert payload["request_id"] == request_id
    assert payload["conversation_id"] == conversation_id
    assert payload["text"] == text


@given(
    st.sampled_from(list(ReceiptState)),
    st.sampled_from(list(ErrorKind)),
    st.text(min_size=1, max_size=40),
)
def test_a_receipt_carries_its_error(state: ReceiptState, kind: ErrorKind, message: str) -> None:
    """Serialization: a receipt that failed carries the error it failed with."""
    receipt = Receipt(
        request_id="pr-42",
        state=state,
        error=ErrorInfo(kind=kind, message=message),
    )
    payload = receipt.to_json()
    assert payload["error"] is not None
    assert payload["error"]["kind"] == kind.value
    assert payload["error"]["message"] == message


@given(st.integers(min_value=1, max_value=3600), st.text(max_size=20))
def test_work_never_runs_below_its_floor(timeout: int, model: str) -> None:
    """Domain invariant: a turn never runs below the floor the domain fixes."""
    request = WorkRequest(task="ship it", channel=ChannelOptions(timeout=timeout, model=model))
    assert request.channel.timeout >= WORK_TIMEOUT_FLOOR
    # An explicit model wins; the default only applies when the flag is omitted.
    assert request.channel.model == model


@given(st.integers(min_value=1, max_value=3600))
def test_work_picks_its_model_when_none_is_given(timeout: int) -> None:
    """Domain invariant: without a model, the domain's own model is used."""
    request = WorkRequest(task="ship it", channel=ChannelOptions(timeout=timeout))
    assert request.channel.model == WORK_MODEL


#: A plan step of a delegation packet.
PLAN_STEP = st.tuples(st.integers(), st.text(), st.text(), st.text())


@given(
    st.text(),
    st.lists(st.text(), max_size=5),
    st.lists(PLAN_STEP, max_size=5),
    st.lists(st.text(), max_size=5),
    st.sampled_from(list(DelegationVerdict)),
)
def test_a_delegation_packet_survives_the_json_round_trip(
    goal: str,
    summary: list[str],
    plan: list[tuple[int, str, str, str]],
    risks: list[str],
    verdict: DelegationVerdict,
) -> None:
    """The packet is parsed from a model's reply: what comes in comes back."""
    packet = DelegationPacket(
        goal=goal,
        summary=summary,
        plan=[
            PlanStep(step=step, action=action, target=target, success_criteria=criteria)
            for step, action, target, criteria in plan
        ],
        risks=risks,
        verdict=verdict,
    )
    again = DelegationPacket.model_validate_json(packet.model_dump_json())
    assert again == packet
    assert again.verdict == verdict


@given(
    st.text(min_size=1),
    st.text(),
    st.text(),
    st.text(),
    st.sampled_from(list(DelegationVerdict)),
)
def test_a_packet_without_a_goal_is_refused(
    goal: str, summary: str, risks: str, tests: str, verdict: DelegationVerdict
) -> None:
    """A packet without its goal is not a packet."""
    with pytest.raises(ValidationError):
        DelegationPacket.model_validate(
            {"summary": [summary], "risks": [risks], "tests": [tests], "verdict": verdict.value}
        )


@given(st.text(), st.sampled_from(list(DelegationVerdict)))
def test_a_packet_with_an_unknown_verdict_is_refused(goal: str, verdict: DelegationVerdict) -> None:
    """The verdict is one of the three the contract names."""
    with pytest.raises(ValidationError):
        DelegationPacket.model_validate({"goal": goal, "verdict": f"{verdict.value}-maybe"})


@given(st.text(min_size=1), st.booleans(), st.text())
def test_a_tool_result_survives_the_json_round_trip(tool_id: str, ok: bool, content: str) -> None:
    """The tool result is parsed from another process: what comes in comes back."""
    result = ToolResult(id=tool_id, ok=ok, content=content)
    assert ToolResult.model_validate_json(result.model_dump_json()) == result


@given(st.text(min_size=1), st.text(), st.dictionaries(st.text(), JSON_VALUE, max_size=5))
def test_a_tool_spec_survives_the_json_round_trip(
    name: str, description: str, input_schema: dict[str, object]
) -> None:
    """The tool catalog is read by another process: the schema survives."""
    spec = ToolSpec(name=name, description=description, input_schema=input_schema)
    assert ToolSpec.model_validate_json(spec.model_dump_json()) == spec


# ---------------------------------------------------------------------------
# The receipt lifecycle
#
# The receipt is the durable record of one request: an id whose request may
# have reached ChatGPT is never sent again. These properties state that rule
# for EVERY path through the lifecycle, not for the three a test author
# thought of — the transitions and the may-send invariant together.
# ---------------------------------------------------------------------------

#: The outcomes that record a reply: the turn completed, whatever the state
#: of the receipt says now.
REPLY_OUTCOMES = ("completed", "schema_violation", "unparseable")

#: The reported states the contract names (`contract.json` → `receipts.states`).
CONTRACT_REPORTED_STATES = {
    str(entry["reported_state"]) for entry in CONTRACT["receipts"]["states"]
}

#: A step of the lifecycle: the state the receipt moves to, and what the
#: channel observed about the submission.
LIFECYCLE_STEP = st.tuples(st.sampled_from(list(ReceiptState)), st.sampled_from(list(Submitted)))


@given(st.sampled_from(list(ReceiptState)), st.sampled_from(list(Submitted)))
def test_only_a_proven_unsent_request_frees_its_id(
    state: ReceiptState, submitted: Submitted
) -> None:
    """Domain invariant: only `failed` + `no` frees the id."""
    receipt = Receipt(request_id="pr-42", state=state, submitted=submitted)
    assert may_send(receipt) == (state is ReceiptState.failed and submitted is Submitted.no)
    # No receipt at all means the id was never used.
    assert may_send(None)


@given(st.sampled_from(list(Submitted)), st.sampled_from(list(Submitted)))
def test_a_submission_is_never_downgraded(current: Submitted, observed: Submitted) -> None:
    """Domain invariant: once the prompt reached ChatGPT, it stays sent."""
    merged = merge_submitted(current, observed)
    if current is Submitted.yes:
        assert merged is Submitted.yes
    else:
        assert merged is observed


@given(st.lists(LIFECYCLE_STEP, max_size=6))
def test_a_submitted_request_is_never_resendable_again(
    steps: list[tuple[ReceiptState, Submitted]],
) -> None:
    """Domain invariant: a prompt that may have reached ChatGPT is never sent again.

    The walk follows the frozen lifecycle: only a real transition moves the
    receipt, and the submission is never downgraded. Once the submission is
    anything but `no`, no state of the lifecycle frees the id.
    """
    state = ReceiptState.accepted
    submitted = Submitted.no
    for target, observed in steps:
        if not can_transition(state, target):
            continue
        state = target
        submitted = merge_submitted(submitted, observed)
        receipt = Receipt(request_id="pr-42", state=state, submitted=submitted)
        if submitted is not Submitted.no:
            assert not may_send(receipt), f"{state}/{submitted} must not free the id"


@given(st.sampled_from(list(ReceiptState)))
def test_the_lifecycle_ends(state: ReceiptState) -> None:
    """Domain invariant: a receipt that is over is never rewritten."""
    if state in (ReceiptState.completed, ReceiptState.failed):
        for target in ReceiptState:
            assert not can_transition(state, target), f"{state} must be terminal"
    else:
        assert can_transition(state, ReceiptState.failed)


@given(
    st.sampled_from(list(ReceiptState)),
    st.booleans(),
    st.sampled_from((*REPLY_OUTCOMES, "failed", "")),
)
def test_the_reported_state_is_always_a_contract_state(
    state: ReceiptState, owner_alive: bool, outcome: str
) -> None:
    """Compatibility: the reported state is one the contract names."""
    receipt = Receipt(
        request_id="pr-42",
        state=state,
        outcome=outcome or None,
    )
    assert reported_state(receipt, owner_alive) in CONTRACT_REPORTED_STATES
