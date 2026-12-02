"""The oversized-prompt recovery, decided offline (issue #33).

The policy has one permission to send again — ChatGPT visibly refused THIS
attempt for its size — and one thing it may change: the explicitly reducible
context. Everything here is decided against a fake page: no browser, no
chatgpt.com, no account quota.

The corpus (`docs/failure-semantics-corpus.md` §8) is the specification, and
each case below is named after it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from itertools import pairwise

import pytest

from chatgpt_use.application.ask import AskInput, Ports, message_for, send_with_reduction
from chatgpt_use.domain.errors import AppError, ErrorKind, Submitted
from chatgpt_use.domain.reduction import (
    REDUCTION_SCHEDULE,
    Message,
    PromptRejectedTooLong,
    Segment,
    SegmentKind,
    classify_rejection,
    fenced,
    reduce_message,
)
from chatgpt_use.domain.turn import Deadline, RejectionReading


def reading(
    text: str, counts: dict[str, int] | None = None, rewrites: dict[str, int] | None = None
) -> RejectionReading:
    """A page snapshot: the notices it shows, how many of each, and the writes."""
    return RejectionReading(text=text, counts=counts or {}, rewrites=rewrites or {})


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakePrompt:
    """A page that answers from a script and remembers every message typed."""

    def __init__(self, *replies: BaseException | str) -> None:
        self.script = list(replies) or ["the reply"]
        self.sent: list[str] = []

    @property
    def timeout(self) -> float:
        return 30.0

    @property
    def conversation_id(self) -> str | None:
        return "chat-1"

    async def send(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        self.sent.append(message)
        step = self.script[min(len(self.sent) - 1, len(self.script) - 1)]
        if isinstance(step, BaseException):
            raise step
        return step

    async def send_attempts(
        self,
        messages: AsyncIterator[str],
        *,
        deadline: Deadline | None = None,
        images: Sequence[str] = (),
    ) -> str:
        """The port's contract: one hold, one attempt at a time.

        A fake answers from its script; the real channel holds the shared tab
        across the same sequence.
        """
        payload = await messages.__anext__()
        while True:
            try:
                return await self.send(payload, budget=30.0, images=images)
            except PromptRejectedTooLong:
                payload = await messages.__anext__()


def too_long() -> PromptRejectedTooLong:
    return PromptRejectedTooLong("ChatGPT rejected the message as too long: 'too long'")


def run(message: Message, prompt: FakePrompt, *replies: BaseException | str) -> Ports:
    """The ports of one run, with the reductions recorded on `lines`."""
    return Ports(prompt=prompt, say=lines.append)


lines: list[str] = []


@pytest.fixture(autouse=True)
def _reset() -> None:
    lines.clear()


def big_message(prompt: str = "do the thing", size: int = 4000) -> Message:
    return message_for(
        AskInput(
            prompt=prompt,
            files=(_file("a.py", size),),
            context="stdin context",
        )
    )


def _file(path: str, size: int):
    from chatgpt_use.application.ask import ContextFile

    return ContextFile(path=path, text="x" * size)


# ---------------------------------------------------------------------------
# The corpus cases
# ---------------------------------------------------------------------------


def test_case_8_1_a_confirmed_rejection_reduces_the_context_and_retries() -> None:
    """8.1 — the exact too-long message on the current attempt: reduce the
    explicitly reducible context and retry, and change nothing else."""
    message = big_message()
    prompt = FakePrompt(too_long(), "the answer")
    reply = asyncio.run(
        send_with_reduction(message, run(message, prompt), deadline=Deadline.in_seconds(30))
    )
    assert reply == "the answer"
    assert len(prompt.sent) == 2
    # The instruction is byte-identical on both attempts; only context moved.
    assert "do the thing" in prompt.sent[0] and "do the thing" in prompt.sent[1]
    assert len(prompt.sent[1]) < len(prompt.sent[0])
    assert any("omitted" in line for line in lines)


def test_case_8_1_reducing_on_a_different_error_is_forbidden() -> None:
    """8.1 — only the too-long rejection permits a retry: a generic failure
    (a timeout, a page error) never reduces and never resends."""
    message = {
        "1": big_message(),
        "2": big_message(),
    }
    assert message  # the same message is reused below; kept for symmetry
    for failure in (
        AppError(ErrorKind.timeout, "chrome-use timed out"),
        AppError(ErrorKind.page_blocked, "a dialog is up"),
        AppError(ErrorKind.rate_limited, "too many requests"),
        AppError(ErrorKind.submit_unknown, "the submit was not confirmed"),
    ):
        prompt = FakePrompt(failure, "never reached")
        with pytest.raises(AppError) as caught:
            asyncio.run(
                send_with_reduction(
                    big_message(), run(big_message(), prompt), deadline=Deadline.in_seconds(30)
                )
            )
        assert caught.value is failure
        assert len(prompt.sent) == 1, "a failure that is not a refusal must not be resent"


def test_case_8_2_a_stale_rejection_reduces_nothing() -> None:
    """8.2 — a similar-looking rejection from a PREVIOUS turn is not evidence
    about this one, so the current attempt is left alone."""
    assert classify_rejection(reading("too long ago the previous turn was rejected")) is None
    stale = "The message you submitted was too long, please edit it and resubmit"
    assert classify_rejection(reading(stale), baseline=reading(stale)) is None, (
        "the same text was already there"
    )
    fresh = classify_rejection(reading(stale))
    assert fresh is not None
    assert "too long" in fresh.evidence


def test_case_8_3_a_max_tokens_reply_is_not_a_prompt_rejection() -> None:
    """8.3 — an assistant answer cut off by `max_tokens` is an incomplete
    output, not an incoming-message refusal; the two must never be confused."""
    from chatgpt_use.domain.turn import ServerTurn, judge_record

    with pytest.raises(AppError) as caught:
        judge_record(ServerTurn(done=True, text="half an answer", finish="max_tokens"))
    assert caught.value.kind is ErrorKind.incomplete
    # That text carries no rejection phrase, so no classifier sees one.
    assert classify_rejection(reading("half an answer")) is None


def test_case_8_4_a_timeout_cancel_or_transport_failure_never_resends() -> None:
    """8.4 — after the submit, a timeout, a cancel or a lost transport is not
    permission to reduce and resend: the prompt may already be on the server."""
    for failure in (
        AppError(ErrorKind.timeout, "the turn's budget is spent", submitted=Submitted.yes),
        AppError(ErrorKind.incomplete, "the tab went away", submitted=Submitted.yes),
        AppError(ErrorKind.submit_unknown, "ambiguous", submitted=Submitted.unknown),
    ):
        prompt = FakePrompt(failure)
        with pytest.raises(AppError):
            asyncio.run(
                send_with_reduction(
                    big_message(), run(big_message(), prompt), deadline=Deadline.in_seconds(30)
                )
            )
        assert len(prompt.sent) == 1
        assert lines == [], "nothing may be reported as omitted when nothing was"


def test_case_8_5_required_content_alone_too_large_is_an_actionable_terminal_error() -> None:
    """8.5 — with no reducible context left, the prompt itself is too large:
    report a terminal error that says what to do, and stop looping."""
    message = Message((Segment(label="prompt", text="p" * 50, kind=SegmentKind.required),))
    prompt = FakePrompt(too_long())
    with pytest.raises(AppError) as caught:
        asyncio.run(
            send_with_reduction(message, run(message, prompt), deadline=Deadline.in_seconds(30))
        )
    assert caught.value.kind is ErrorKind.not_submitted
    assert caught.value.submitted is Submitted.no
    assert "Shorten the prompt" in caught.value.message
    assert len(prompt.sent) == 1, "a prompt with nothing to trim must not be sent twice"


def test_case_8_5_the_schedule_is_bounded() -> None:
    """8.5 — repeated rejections stop at the schedule, never in a loop."""
    message = big_message()
    prompt = FakePrompt(*([too_long()] * 20))
    with pytest.raises(AppError) as caught:
        asyncio.run(
            send_with_reduction(message, run(message, prompt), deadline=Deadline.in_seconds(60))
        )
    assert caught.value.kind is ErrorKind.not_submitted
    assert len(prompt.sent) == len(REDUCTION_SCHEDULE)


def test_case_8_6_multibyte_text_and_required_content_survive_the_reduction() -> None:
    """8.6 — cutting a multibyte character or dropping required content is
    forbidden: both survive every attempt intact."""
    required = "Ünïcödé ✓ 日本語 — the instruction"
    message = Message(
        (
            Segment(
                label="file:a.md",
                text="日本語のテキスト" * 400,
                kind=SegmentKind.context,
                priority=0,
                header="Context file: a.md\n",
            ),
            Segment(label="prompt", text=required, kind=SegmentKind.required),
        )
    )
    for attempt in range(1, len(REDUCTION_SCHEDULE) + 1):
        plan = reduce_message(message, attempt)
        assert required in plan.message.render()
        # Every code point is a whole character: slicing never splits one.
        for segment in plan.message.segments:
            if segment.kind is SegmentKind.context:
                segment.text.encode("utf-8")  # a broken surrogate would raise
                assert "\ufffd" not in segment.text

    prompt = FakePrompt(too_long(), too_long(), "ok")
    asyncio.run(
        send_with_reduction(message, run(message, prompt), deadline=Deadline.in_seconds(60))
    )
    assert all(required in sent for sent in prompt.sent)


def test_case_8_6_structured_required_content_is_not_corrupted() -> None:
    """8.6 — a fenced protocol block in the required text keeps its fences: the
    reduction only ever touches the context segments."""
    required = 'Reply with:\n```json\n{"status": "ok"}\n```'
    message = message_for(AskInput(prompt=required, files=(_file("big.txt", 5000),), context="ctx"))
    for attempt in range(1, len(REDUCTION_SCHEDULE) + 1):
        render = reduce_message(message, attempt).message.render()
        assert render.endswith(required), attempt
        assert render.count("```json") == 1


# ---------------------------------------------------------------------------
# The reducer itself: pure, deterministic, Unicode-safe
# ---------------------------------------------------------------------------


def test_the_first_attempt_renders_exactly_the_message_it_always_was() -> None:
    """Attempt 1 is untrimmed: the message the Rust `compose` sends."""
    message = message_for(AskInput(prompt="the prompt", files=(_file("a.py", 5),), context="stdin"))
    assert message.render() == (
        f"Context file: a.py\n{fenced('xxxxx')}\n\n"
        f"Additional context:\n{fenced('stdin')}\n\n"
        "the prompt"
    )
    assert reduce_message(message, 1).changed is False


def test_reduction_is_deterministic() -> None:
    """The same message and attempt always produce the same bytes."""
    message = big_message()
    assert (
        reduce_message(message, 3).message.render() == reduce_message(message, 3).message.render()
    )


def test_reduction_keeps_the_original_message_immutable() -> None:
    """The caller's request is never mutated: a retry makes a new payload."""
    message = big_message()
    before = message.render()
    reduce_message(message, 5)
    assert message.render() == before


def test_higher_priority_context_is_kept_longest() -> None:
    """The reducer spends the budget on the most specific context first."""
    message = Message(
        (
            Segment(label="low", text="L" * 100, kind=SegmentKind.context, priority=0),
            Segment(label="high", text="H" * 100, kind=SegmentKind.context, priority=9),
            Segment(label="prompt", text="required", kind=SegmentKind.required),
        )
    )
    plan = reduce_message(message, 2)  # half the budget: 100 characters
    kept = {segment.label: len(segment.text) for segment in plan.message.segments}
    # The high-priority segment gets its whole 100; the low one is all marker.
    assert "H" * 100 in plan.message.render()
    assert "L" * 100 not in plan.message.render()
    assert kept["prompt"] == len("required")


def test_empty_context_is_not_a_reduction() -> None:
    """A message with no reducible context never reports an omission."""
    message = Message((Segment(label="prompt", text="only this", kind=SegmentKind.required),))
    assert reduce_message(message, 5).changed is False


def test_a_huge_omission_leaves_a_visible_marker() -> None:
    """A segment reduced to nothing says so, rather than vanishing silently."""
    message = big_message()
    plan = reduce_message(message, len(REDUCTION_SCHEDULE))
    render = plan.message.render()
    assert "omitted" in render
    assert "file:a.py" in render


# ---------------------------------------------------------------------------
# PR #48 review regressions
# ---------------------------------------------------------------------------


def test_a_step_that_would_grow_the_message_is_not_taken() -> None:
    """#48/5: an omission marker can be longer than the text it replaces.

    A one-character file becomes a marker of tens of characters, so the next
    schedule step would send a LARGER payload — and every step after it the
    same one. The retry must stop at the first attempt.
    """
    message = Message(
        (
            Segment(
                label="file:tiny.txt",
                text="x",
                kind=SegmentKind.context,
                priority=0,
                header="Context file: tiny.txt\n",
            ),
            Segment(label="prompt", text="do it", kind=SegmentKind.required),
        )
    )
    first, second = reduce_message(message, 1), reduce_message(message, 2)
    assert len(second.message.render()) > len(first.message.render()), "the fixture must grow"
    assert second.shrinks is False, "a growing step does not count as progress"

    prompt = FakePrompt(*([too_long()] * 5))
    with pytest.raises(AppError):
        asyncio.run(
            send_with_reduction(message, run(message, prompt), deadline=Deadline.in_seconds(60))
        )
    assert len(prompt.sent) == 1, "the same too-large payload must not be sent twice"


def test_several_tiny_files_never_resend_the_same_payload() -> None:
    """#48/5: many small files reach the "all markers" state quickly."""
    message = Message(
        (
            *(
                Segment(
                    label=f"file:{index}.txt",
                    text="ab",
                    kind=SegmentKind.context,
                    priority=index,
                    header=f"Context file: {index}.txt\n",
                )
                for index in range(4)
            ),
            Segment(label="prompt", text="do it", kind=SegmentKind.required),
        )
    )
    prompt = FakePrompt(*([too_long()] * 9))
    with pytest.raises(AppError):
        asyncio.run(
            send_with_reduction(message, run(message, prompt), deadline=Deadline.in_seconds(60))
        )
    sizes = [len(sent) for sent in prompt.sent]
    assert all(later < earlier for earlier, later in pairwise(sizes)), sizes


def test_an_unrelated_notice_next_to_an_old_rejection_is_not_a_new_rejection() -> None:
    """#48/6: only the refusal phrases are compared, not the whole page text."""
    stale = "The message you submitted was too long, please edit it and resubmit"
    # The old refusal is still there, and a different notice appeared beside it.
    assert (
        classify_rejection(reading(f"{stale}\n\nYou have 3 credits left"), baseline=reading(stale))
        is None
    )
    # A genuinely new refusal is still seen.
    fresh = classify_rejection(reading(stale), baseline=reading("You have 3 credits left"))
    assert fresh is not None


def test_a_rejection_carrying_only_whitespace_is_not_a_second_refusal() -> None:
    """#48/6: the same phrase, reflowed, is the same refusal."""
    one = "The message you submitted was too long, please edit it and resubmit"
    two = "The message you submitted was   too long,\nplease edit it and resubmit"
    assert classify_rejection(reading(two), baseline=reading(one)) is None


# ---------------------------------------------------------------------------
# Review round five: an identical second refusal is not a stale one
# ---------------------------------------------------------------------------

_TOO_LONG = "The message you submitted was too long, please edit it and resubmit"


def test_an_identical_second_refusal_is_fresh() -> None:
    """The old notice stays and the same wording is refused again.

    Comparing only the texts made this indistinguishable from a stale notice,
    so the retry schedule stopped after a single reduction even though every
    smaller attempt was refused too.
    """
    assert (
        classify_rejection(
            reading(_TOO_LONG, {_TOO_LONG: 1}), baseline=reading(_TOO_LONG, {_TOO_LONG: 1})
        )
        is None
    )
    second = classify_rejection(
        reading(_TOO_LONG, {_TOO_LONG: 2}), baseline=reading(_TOO_LONG, {_TOO_LONG: 1})
    )
    assert second is not None, "the page now shows the refusal twice"


def test_the_same_node_with_new_text_is_fresh() -> None:
    """One alert, re-filled: the count is unchanged but the page changed."""
    stale = "You have 3 credits left"
    fresh = classify_rejection(
        reading(_TOO_LONG, {_TOO_LONG: 1}), baseline=reading(stale, {stale: 1})
    )
    assert fresh is not None


def test_a_notice_filled_again_is_a_new_refusal() -> None:
    """The same node, the same wording — only the WRITE tells the two apart.

    The count of the phrase does not change, so a refusal that reuses the
    notice it already had would look like the stale notice that never went
    away, and the retry schedule would stop after a single reduction.
    """
    fresh = classify_rejection(
        reading(_TOO_LONG, {_TOO_LONG: 1}, {_TOO_LONG: 1}),
        baseline=reading(_TOO_LONG, {_TOO_LONG: 1}),
    )
    assert fresh is not None, "the notice was written again after the baseline"


def test_a_notice_left_alone_is_not_a_new_refusal() -> None:
    """The old notice stays and nothing was written: nothing may be reduced."""
    assert (
        classify_rejection(
            reading(_TOO_LONG, {_TOO_LONG: 1}, {_TOO_LONG: 1}),
            baseline=reading(_TOO_LONG, {_TOO_LONG: 1}, {_TOO_LONG: 1}),
        )
        is None
    )


def test_a_write_of_another_notice_is_not_a_refusal() -> None:
    """A page that re-renders something else is not evidence of a refusal."""
    other = "You have 3 credits left"
    assert (
        classify_rejection(
            reading(_TOO_LONG, {_TOO_LONG: 1}, {other: 1}),
            baseline=reading(_TOO_LONG, {_TOO_LONG: 1}),
        )
        is None
    )


def test_an_old_notice_alone_is_not_a_refusal() -> None:
    """Nothing new happened, so nothing may be reduced."""
    assert classify_rejection(reading(_TOO_LONG), baseline=reading(_TOO_LONG)) is None
    assert classify_rejection(reading("")) is None
    assert classify_rejection(reading("a different notice")) is None


def test_the_probe_counts_every_occurrence_rather_than_deduplicating() -> None:
    """The count is what makes the case above visible at all."""
    from chatgpt_use.domain.reduction import _counts

    assert _counts(_TOO_LONG) == {_TOO_LONG.lower(): 1}
    assert _counts(f"{_TOO_LONG}\n\n{_TOO_LONG}") == {_TOO_LONG.lower(): 2}


def test_a_second_identical_refusal_allows_the_next_reduction_step() -> None:
    """End to end: two identical refusals, two reductions, then acceptance."""
    message = Message(
        (
            Segment(
                label="file:big.txt",
                text="x" * 6000,
                kind=SegmentKind.context,
                priority=0,
                header="Context file: big.txt\n",
            ),
            Segment(label="prompt", text="do it", kind=SegmentKind.required),
        )
    )

    class Repeating(FakePrompt):
        """A page that keeps the old notice and adds an identical one."""

        def __init__(self) -> None:
            super().__init__(too_long(), too_long(), too_long(), "the answer")
            self.counts: dict[str, int] = {}

        async def send(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
            self.counts[_TOO_LONG] = self.counts.get(_TOO_LONG, 0) + 1
            return await super().send(message, budget=budget, images=images)

    prompt = Repeating()
    reply = asyncio.run(
        send_with_reduction(message, run(message, prompt), deadline=Deadline.in_seconds(120))
    )
    assert reply == "the answer"
    assert len(prompt.sent) == 4, "three reductions were needed, so three retries ran"
    sizes = [len(sent) for sent in prompt.sent]
    assert all(later < earlier for earlier, later in pairwise(sizes)), sizes


# ---------------------------------------------------------------------------
# Review round eight: upload state is a count, and says so
# ---------------------------------------------------------------------------


def test_two_files_with_the_same_basename_are_two_expected_tiles() -> None:
    """The check counts tiles; it cannot tell the files apart, and does not claim to."""
    from chatgpt_use.adapters.browser.page import upload_step

    state = {"form": True, "tiles": 2, "uploading": 0, "failed": 0}
    assert upload_step(state, 2)[0] == "settled"


def test_a_missing_tile_is_not_settled() -> None:
    from chatgpt_use.adapters.browser.page import upload_step

    state = {"form": True, "tiles": 1, "uploading": 0, "failed": 0}
    assert upload_step(state, 2)[0] == "wait"


def test_a_doubled_tile_is_a_failure() -> None:
    """More tiles than files means something else is in the composer."""
    from chatgpt_use.adapters.browser.page import upload_step

    state = {"form": True, "tiles": 3, "uploading": 0, "failed": 0}
    step, why = upload_step(state, 2)
    assert step == "failed"
    assert "3" in why


def test_an_upload_still_in_flight_is_not_settled() -> None:
    from chatgpt_use.adapters.browser.page import upload_step

    state = {"form": True, "tiles": 2, "uploading": 1, "failed": 0}
    assert upload_step(state, 2)[0] == "wait"


def test_a_failure_reported_by_a_flag_rather_than_text_is_seen() -> None:
    """The probe counts `failed` tiles, whatever they say."""
    from chatgpt_use.adapters.browser.page import upload_step

    state = {"form": True, "tiles": 2, "uploading": 0, "failed": 1}
    step, why = upload_step(state, 2)
    assert step == "failed"
    assert "rejected" in why


def test_an_unreadable_state_is_never_settled() -> None:
    from chatgpt_use.adapters.browser.page import upload_step

    for state in ({}, {"form": False}, {"form": True}, {"form": True, "tiles": "2"}):
        assert upload_step(state, 2)[0] == "wait", state
