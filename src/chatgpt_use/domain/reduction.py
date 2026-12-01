"""The outbound ask message as typed segments, and the deterministic reducer.

Issue #33. A message ChatGPT refuses as too long may be retried with *less
context* — never with a rewritten instruction. So the message is built as
segments that say what they are:

- `required` — the caller's instruction and any protocol text. Byte-for-byte
  the same on every attempt, or the retried request is not the request the
  caller made.
- `context` — the `--file` and stdin contents. Reducible, with a priority:
  the higher the priority, the longer it is kept.

`Message.render()` is the exact text the Rust reference (`cmd::ask::compose`)
sends, so the FIRST attempt is unchanged; only a confirmed rejection lets a
later attempt differ, and only inside the context segments.

Nothing here knows about the browser, the receipts or the CLI: the reducer is
a pure function over the message, so the whole policy is decided offline
(failure corpus cases 8.1 to 8.6).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from enum import StrEnum

from .errors import AppError, ErrorKind, Submitted

__all__ = [
    "REDUCTION_SCHEDULE",
    "Message",
    "Omission",
    "PromptRejectedTooLong",
    "Reduction",
    "Rejection",
    "Segment",
    "SegmentKind",
    "classify_rejection",
    "fenced",
]

#: The reducible context budget of each attempt, as a fraction of what the
#: caller sent: attempt 1 is untrimmed, attempt 2 keeps half, then a quarter,
#: an eighth and finally nothing. Bounded on purpose — a rejection that
#: survives every step is the required content being too large, which no
#: amount of trimming fixes (case 8.5).
REDUCTION_SCHEDULE: tuple[float, ...] = (1.0, 0.5, 0.25, 0.125, 0.0)

#: The phrase ChatGPT uses when it refuses an incoming message. It is NOT the
#: assistant's `max_tokens` cut-off (`judge_record` owns that one, case 8.3),
#: and it is not a generic page dialog: the whole phrase has to be there.
_REJECTION = re.compile(r"the\s+message\s+you\s+submitted\s+was\s+too\s+long", re.IGNORECASE)


class SegmentKind(StrEnum):
    """What a segment may be done to when the message is too long."""

    required = "required"
    context = "context"


@dataclass(frozen=True, slots=True)
class Segment:
    """One part of the outbound message, with its provenance.

    `label` names the source for diagnostics (`prompt`, `file:<path>`,
    `stdin`); `header` is what `render()` puts in front of the fenced body of
    a context segment, and is empty for the required one.
    """

    label: str
    text: str
    kind: SegmentKind = SegmentKind.context
    priority: int = 0
    header: str = ""


def fenced(text: str) -> str:
    """`text` in a code fence longer than any backtick run inside it.

    A diff of a Markdown file, say, holds a ``` of its own; a fence that the
    content can close would end the block early and change the message.
    """
    longest = max((len(run) for run in re.split(r"[^`]+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text.rstrip(chr(10))}\n{fence}"


@dataclass(frozen=True, slots=True)
class Message:
    """The outbound ask, as segments. Immutable: a retry makes a new one."""

    segments: tuple[Segment, ...]

    def render(self) -> str:
        """The text this message is: what the Rust `compose` sends, verbatim."""
        out: list[str] = []
        for segment in self.segments:
            if segment.kind is SegmentKind.required:
                out.append(segment.text)
            else:
                out.append(f"{segment.header}{fenced(segment.text)}\n\n")
        return "".join(out)

    @property
    def context_chars(self) -> int:
        """How much reducible text the message carries."""
        return sum(
            len(segment.text) for segment in self.segments if segment.kind is SegmentKind.context
        )


@dataclass(frozen=True, slots=True)
class Omission:
    """One segment of one attempt: how much of it survived, and what it was."""

    label: str
    original: int
    kept: int
    attempt: int

    @property
    def omitted(self) -> int:
        return self.original - self.kept

    def describe(self) -> str:
        """The stderr line for one omission."""
        return (
            f"[attempt {self.attempt}] omitted {self.omitted} of {self.original} "
            f"characters from {self.label} (kept {self.kept})"
        )


@dataclass(frozen=True, slots=True)
class Reduction:
    """The message of one attempt, and what was cut to get there."""

    message: Message
    attempt: int
    omissions: tuple[Omission, ...] = field(default=())

    @property
    def changed(self) -> bool:
        return bool(self.omissions)


def _keep(segment: Segment, keep: int, attempt: int) -> Segment:
    """`segment` cut to `keep` characters, with a visible marker at the cut.

    Unicode-safe by construction: Python strings are sequences of code points,
    so a slice never splits a character. The head and the tail are kept — a
    file's beginning and its end are what a reader needs most — and the marker
    sits between them, inside the fence, so the protocol block stays intact.
    """
    original = len(segment.text)
    if keep >= original:
        return segment
    if keep <= 0:
        body = f"[… {original} characters of {segment.label} omitted …]"
        return replace(segment, text=body)
    head = (keep * 3) // 5
    tail = keep - head
    kept = segment.text[:head]
    if tail > 0:
        kept += segment.text[original - tail :]
    marker = f"\n\n[… {original - len(kept)} characters of {segment.label} omitted …]\n\n"
    return replace(segment, text=f"{kept[:head]}{marker}{kept[head:]}")


def reduce_message(message: Message, attempt: int) -> Reduction:
    """The message of `attempt` (1-based), cut to the schedule's budget.

    Only `context` segments are touched, lowest priority first; the required
    text is copied as it is. The result is deterministic: the same message and
    the same attempt always produce the same bytes, so the same rejection
    corpus decides the same output.
    """
    if not 1 <= attempt <= len(REDUCTION_SCHEDULE):
        raise ValueError(f"attempt {attempt} is outside the schedule")
    fraction = REDUCTION_SCHEDULE[attempt - 1]
    total = message.context_chars
    budget = int(total * fraction)
    reducible = [segment for segment in message.segments if segment.kind is SegmentKind.context]
    # The higher priority keeps its share first; whatever is left is split by
    # priority among the rest. `sorted` is stable, so equal priorities keep
    # the order the caller gave the files in.
    allowance: dict[int, int] = {}
    remaining = budget
    for index in sorted(range(len(reducible)), key=lambda i: reducible[i].priority, reverse=True):
        keep = min(len(reducible[index].text), remaining)
        allowance[index] = keep
        remaining -= keep
    segments: list[Segment] = []
    omissions: list[Omission] = []
    seen = 0
    for segment in message.segments:
        if segment.kind is SegmentKind.required:
            segments.append(segment)
            continue
        keep = allowance[seen]
        seen += 1
        if keep < len(segment.text):
            omissions.append(
                Omission(
                    label=segment.label,
                    original=len(segment.text),
                    kept=keep,
                    attempt=attempt,
                )
            )
        segments.append(_keep(segment, keep, attempt))
    return Reduction(message=Message(tuple(segments)), attempt=attempt, omissions=tuple(omissions))


class PromptRejectedTooLong(AppError):
    """ChatGPT refused *this* attempt's message for its size.

    Typed on purpose: it is the one outcome that permits an automatic retry
    with less context. Nothing was accepted for generation, so it is reported
    as not submitted and no receipt needs its id burned (case 8.1).
    """

    def __init__(self, message: str) -> None:
        super().__init__(ErrorKind.not_submitted, message, submitted=Submitted.no)


@dataclass(frozen=True, slots=True)
class Rejection:
    """The too-long rejection ChatGPT showed, and the text it showed it in."""

    evidence: str

    def error(self) -> PromptRejectedTooLong:
        return PromptRejectedTooLong(
            f"ChatGPT rejected the message as too long: {self.evidence!r} — nothing was sent"
        )


def classify_rejection(visible: str, *, before: str = "") -> Rejection | None:
    """The rejection this page is showing, if it belongs to the current attempt.

    `before` is what the page showed before this attempt was typed. A message
    that was already there is a previous turn's error, and reducing because of
    it would cut the current, unrejected prompt (case 8.2). Only a phrase that
    is new since `before` counts.
    """
    text = visible.strip()
    if not text or text == before.strip():
        return None
    if not _REJECTION.search(text):
        return None
    return Rejection(evidence=text[:400])
