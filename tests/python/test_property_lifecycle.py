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

The lifecycle the machine walks is written out in THIS file, not imported
from the package: a property that asks the code under test whether a step is
allowed proves nothing about it. The package's own helpers are checked
AGAINST that table instead — that is where a regression like
`completed → failed` shows up (review round eleven, finding 2).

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
    Receipt,
    ReceiptState,
    can_close,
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

#: The receipt states the contract names (`contract.json` → `receipts.states`).
CONTRACT_STATES = {str(entry["receipt_state"]) for entry in CONTRACT["receipts"]["states"]}

#: The outcomes that record a reply.
REPLY_OUTCOMES = ("completed", "schema_violation", "unparseable")

#: The end that was confirmed: the request was stopped on purpose, so nothing
#: rewrites it.
CANCELLED = "cancelled"

#: The frozen lifecycle, written out HERE: `accepted → submitted → completed
#: | failed`, and the two end states are terminal. A failed request whose end
#: was not confirmed may still be finished by a reply that arrives late —
#: that is the recovery `resume` exists for — so `failed` has one way out
#: and `completed` has none.
LIFECYCLE: dict[str, frozenset[str]] = {
    "accepted": frozenset({"submitted", "failed"}),
    "submitted": frozenset({"completed", "failed"}),
    "completed": frozenset(),
    "failed": frozenset(),
}


def may_step(current: str, target: str) -> bool:
    """May a receipt move from `current` to `target`? The plain lifecycle."""
    return target in LIFECYCLE[current]


def may_recover(state: str, submitted: Submitted, outcome: str | None) -> bool:
    """May a reply that arrives later still finish this request?

    Only a failed request that was waiting for an answer: one whose prompt
    may have reached ChatGPT, and whose end was not confirmed.
    """
    return state == "failed" and submitted is not Submitted.no and outcome != CANCELLED


def test_the_contract_names_exactly_the_states_the_oracle_knows() -> None:
    """The table above is the contract's, not the package's."""
    assert set(LIFECYCLE) == CONTRACT_STATES


class ReceiptLifecycle(RuleBasedStateMachine):
    """One receipt, walked by the events that can happen to it."""

    def __init__(self) -> None:
        super().__init__()
        self.state = "accepted"
        self.submitted = Submitted.no
        self.outcome: str | None = None
        #: Whether the prompt is known to have reached ChatGPT.
        self.sent = False
        #: Every step the walk took, with the receipt it was taken on.
        self.steps: list[tuple[str, str, Submitted, str | None]] = []

    @property
    def receipt(self) -> Receipt:
        """The receipt as it stands right now."""
        return Receipt(
            request_id="pr-42",
            state=ReceiptState(self.state),
            submitted=self.submitted,
            outcome=self.outcome,
        )

    def _move(self, target: str, outcome: str | None = None) -> None:
        """Take a step, and remember the receipt it was taken on."""
        self.steps.append((self.state, target, self.submitted, self.outcome))
        self.state = target
        if outcome is not None:
            self.outcome = outcome

    # -- the events ---------------------------------------------------------

    @rule()
    @precondition(lambda self: may_step(self.state, "submitted"))
    def the_prompt_is_sent(self) -> None:
        """Enter was pressed: the prompt reached ChatGPT."""
        self._move("submitted")
        self.submitted = merge_submitted(self.submitted, Submitted.yes)
        self.sent = True

    @rule()
    @precondition(lambda self: may_step(self.state, "failed"))
    def the_request_fails(self) -> None:
        """The turn ended without an answer."""
        self._move("failed", "failed")

    @rule(observed=st.sampled_from(list(Submitted)))
    def the_channel_reports(self, observed: Submitted) -> None:
        """What the channel saw about the submission."""
        self.submitted = merge_submitted(self.submitted, observed)
        if self.submitted is Submitted.yes:
            self.sent = True

    @rule()
    @precondition(lambda self: self.state == "submitted")
    def an_answer_arrives(self) -> None:
        """The answer of a request that was submitted and is still waiting.

        An answer can only arrive for a request that was sent: a receipt
        that is still `accepted` has nobody to answer.

        The answer CLOSES the receipt: the reply is the end of the request,
        and nothing rewrites it afterwards (review round eighteen, finding 1).
        """
        self._move("completed", "completed")

    @rule()
    @precondition(lambda self: may_step(self.state, "failed"))
    def the_request_is_cancelled(self) -> None:
        """The request was stopped on purpose: the end is confirmed."""
        self._move("failed", CANCELLED)

    @rule()
    @precondition(lambda self: may_recover(self.state, self.submitted, self.outcome))
    def the_late_answer_recovers_the_request(self) -> None:
        """A failed request that was waiting for an answer is finished by it."""
        self._move("completed", "completed")

    # -- the invariants -----------------------------------------------------

    @invariant()
    def every_step_is_one_the_contract_allows(self) -> None:
        """The walk never left the lifecycle."""
        for before, after, submitted, outcome in self.steps:
            allowed = may_step(before, after) or (
                before == "failed"
                and after == "completed"
                and may_recover(before, submitted, outcome)
            )
            assert allowed, f"{before} → {after}"

    @invariant()
    def the_code_under_test_agrees_with_the_contract(self) -> None:
        """`can_transition` must be the table above, for every state.

        The regression this catches: `completed → failed` becoming allowed
        in the package while the machine — which asks its own table — walks
        on as if nothing had changed.
        """
        for current in CONTRACT_STATES:
            for target in CONTRACT_STATES:
                assert can_transition(ReceiptState(current), ReceiptState(target)) == may_step(
                    current, target
                ), f"{current} → {target}"

    @invariant()
    def the_close_rule_agrees_with_the_contract(self) -> None:
        """`can_close` must allow exactly the steps the machine took."""
        for before, after, submitted, outcome in self.steps:
            receipt = Receipt(
                request_id="pr-42",
                state=ReceiptState(before),
                submitted=submitted,
                outcome=outcome,
            )
            allowed = may_step(before, after) or (
                before == "failed"
                and after == "completed"
                and may_recover(before, submitted, outcome)
            )
            assert can_close(receipt, ReceiptState(after)) == allowed, (
                f"{before} → {after} ({submitted}/{outcome})"
            )

    @invariant()
    def a_request_that_reached_chatgpt_is_never_sent_again(self) -> None:
        """The safety rule: an id whose prompt reached ChatGPT is never freed."""
        if self.sent:
            assert not may_send(self.receipt), f"{self.state}/{self.submitted} freed the id"

    @invariant()
    def only_a_proven_unsent_failure_frees_the_id(self) -> None:
        """`contract.json` → `receipts.may_send_rule`, over every state."""
        assert may_send(self.receipt) == (
            self.state == "failed" and self.submitted is Submitted.no
        ), f"{self.state}/{self.submitted}"

    @invariant()
    def a_receipt_that_is_over_is_never_rewritten(self) -> None:
        """The frozen lifecycle: `completed` has no way out at all.

        A failed request has exactly one: the reply that arrives late, and
        only while its end was not confirmed.
        """
        for before, after, submitted, outcome in self.steps:
            assert before != "completed", "a completed receipt was rewritten"
            if before == "failed":
                assert after == "completed" and may_recover(before, submitted, outcome), (
                    f"a failed receipt was rewritten as {after}"
                )

    @invariant()
    def a_reply_closes_the_receipt(self) -> None:
        """A receipt that recorded a reply is over: it is `completed`.

        The answer and the close are one write in the package (`finish`), so
        a receipt that still waits while it holds a reply is a model that
        lets a later cancel or failure rewrite it (review round eighteen,
        finding 1).
        """
        if self.outcome in REPLY_OUTCOMES:
            assert self.state == "completed", f"a reply in {self.state}/{self.outcome}"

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
        """A request that was stopped on purpose is over — and the code agrees."""
        assert recoverable(self.receipt) == may_recover(self.state, self.submitted, self.outcome)


#: The machine, as a test.
test_the_receipt_lifecycle = ReceiptLifecycle.TestCase
