"""The receipt lifecycle, walked as a state machine (issue #57).

`test_domain.py` checks one transition at a time, and
`test_property_domain.py` walks a list of steps. Neither walks the *events*
of a request in any order — the prompt is sent, the request fails, an answer
arrives late, the request is cancelled — and checks the rules after every
one of them.

The rules are the ones the contract fixes:

* a request that may have reached ChatGPT is never sent again;
* only a receipt with state `failed` and submitted `no` frees its id;
* a receipt that is over is never rewritten;
* the state a receipt reports is one the contract names.

`hypothesis.stateful.RuleBasedStateMachine` walks the lifecycle in every
order the rules allow and checks them after every step.
"""

from __future__ import annotations

import json
from pathlib import Path

from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from chatgpt_use.domain.errors import Submitted
from chatgpt_use.domain.models import (
    RECEIPT_TRANSITIONS,
    TERMINAL_OUTCOMES,
    Receipt,
    ReceiptState,
    can_transition,
    has_reply,
    may_send,
    merge_submitted,
    recoverable,
    reported_state,
)

CONTRACT = json.loads(
    (Path(__file__).resolve().parents[2] / "docs" / "contract" / "contract.json").read_text(
        encoding="utf-8"
    )
)

#: The reported states the contract names (`contract.json` → `receipts.states`).
CONTRACT_REPORTED_STATES = {
    str(entry["reported_state"]) for entry in CONTRACT["receipts"]["states"]
}

#: The outcomes that record a reply.
REPLY_OUTCOMES = ("completed", "schema_violation", "unparseable")


class ReceiptLifecycle(RuleBasedStateMachine):
    """One receipt, walked by the events that can happen to it."""

    def __init__(self) -> None:
        super().__init__()
        self.state = ReceiptState.accepted
        self.submitted = Submitted.no
        self.outcome: str | None = None
        #: Whether the prompt is known to have reached ChatGPT.
        self.sent = False

    @property
    def receipt(self) -> Receipt:
        """The receipt as it stands right now."""
        return Receipt(
            request_id="pr-42",
            state=self.state,
            submitted=self.submitted,
            outcome=self.outcome,
        )

    # -- the events ---------------------------------------------------------

    @rule()
    @precondition(lambda self: can_transition(self.state, ReceiptState.submitted))
    def the_prompt_is_sent(self) -> None:
        """Enter was pressed: the prompt reached ChatGPT."""
        self.state = ReceiptState.submitted
        self.submitted = merge_submitted(self.submitted, Submitted.yes)
        self.sent = True

    @rule()
    @precondition(lambda self: can_transition(self.state, ReceiptState.failed))
    def the_request_fails(self) -> None:
        """The turn ended without an answer."""
        self.state = ReceiptState.failed
        self.outcome = "failed"

    @rule()
    @precondition(lambda self: can_transition(self.state, ReceiptState.completed))
    def the_request_completes(self) -> None:
        """The turn ended with an answer."""
        self.state = ReceiptState.completed
        self.outcome = "completed"

    @rule(observed=st.sampled_from(list(Submitted)))
    def the_channel_reports(self, observed: Submitted) -> None:
        """What the channel saw about the submission."""
        self.submitted = merge_submitted(self.submitted, observed)
        if self.submitted is Submitted.yes:
            self.sent = True

    @rule()
    def an_answer_arrives(self) -> None:
        """The answer of a request that was still waiting for one."""
        if self.state in (ReceiptState.completed, ReceiptState.failed):
            return  # a receipt that is over keeps the outcome it recorded
        self.outcome = "completed"

    @rule()
    @precondition(lambda self: can_transition(self.state, ReceiptState.failed))
    def the_request_is_cancelled(self) -> None:
        """The request was stopped on purpose: the end is confirmed."""
        self.state = ReceiptState.failed
        self.outcome = "cancelled"

    @rule()
    @precondition(lambda self: recoverable(self.receipt))
    def the_late_answer_recovers_the_request(self) -> None:
        """A failed request that was waiting for an answer is finished by it."""
        self.state = ReceiptState.completed
        self.outcome = "completed"

    # -- the invariants -----------------------------------------------------

    @invariant()
    def a_request_that_reached_chatgpt_is_never_sent_again(self) -> None:
        """The safety rule: an id whose prompt reached ChatGPT is never freed."""
        if self.sent:
            assert not may_send(self.receipt), f"{self.state}/{self.submitted} freed the id"

    @invariant()
    def only_a_proven_unsent_failure_frees_the_id(self) -> None:
        """`contract.json` → `receipts.may_send_rule`, over every state."""
        assert may_send(self.receipt) == (
            self.state is ReceiptState.failed and self.submitted is Submitted.no
        ), f"{self.state}/{self.submitted}"

    @invariant()
    def a_receipt_that_is_over_is_never_rewritten(self) -> None:
        """The frozen lifecycle: the end states have no way out."""
        if self.state in (ReceiptState.completed, ReceiptState.failed):
            assert not RECEIPT_TRANSITIONS[self.state], self.state

    @invariant()
    def the_reported_state_is_one_the_contract_names(self) -> None:
        """`contract.json` → `receipts.states`."""
        assert reported_state(self.receipt, True) in CONTRACT_REPORTED_STATES

    @invariant()
    def a_reply_is_recorded_only_by_the_outcomes_the_contract_names(self) -> None:
        """A reply is an outcome, never a state."""
        assert has_reply(self.receipt) == (self.outcome in REPLY_OUTCOMES), self.outcome

    @invariant()
    def a_cancelled_request_is_never_recovered(self) -> None:
        """A request that was stopped on purpose is over."""
        if self.outcome in TERMINAL_OUTCOMES:
            assert not recoverable(self.receipt), self.outcome


#: The machine, as a test.
test_the_receipt_lifecycle = ReceiptLifecycle.TestCase
