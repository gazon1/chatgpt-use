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
from collections.abc import Mapping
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
#: The refusal, up to the end of its sentence. A line break inside the notice
#: is whitespace, not the end of it: the page reflows the text.
#: The opening words of the refusal. The notice that follows is cut at the
#: first blank line or full stop, because the page reflows one notice across
#: lines but never merges two notices into one paragraph.
_REJECTION_START = re.compile(r"the\s+message\s+you\s+submitted\s+was\s+too\s+long", re.IGNORECASE)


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
    """The message of one attempt, and what was cut to get there.

    `changed` is about the SENT TEXT, not about which segments were touched:
    replacing a short file with an omission marker can make the message
    longer, and a retry that sends the same or more is a paid page load for
    nothing (PR #48 review, finding 5).
    """

    message: Message
    attempt: int
    omissions: tuple[Omission, ...] = field(default=())
    previous_chars: int | None = None

    @property
    def changed(self) -> bool:
        return bool(self.omissions)

    @property
    def shrinks(self) -> bool:
        """Is this attempt's message strictly shorter than the previous one?"""
        if self.previous_chars is None:
            return self.changed
        return len(self.message.render()) < self.previous_chars


def _keep(segment: Segment, keep: int) -> Segment:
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
    the same attempt always produce the same bytes.

    Each attempt also knows how long the message it would replace is, so a step
    whose omission marker outweighs the text it hides is visible as one that
    does not shrink — and a retry that sends no less is never worth a page load
    (PR #48 review, finding 5).
    """
    plan = _reduce_once(message, attempt)
    previous = len(_reduce_once(message, attempt - 1).message.render()) if attempt > 1 else None
    return replace(plan, previous_chars=previous)


def _reduce_once(message: Message, attempt: int) -> Reduction:
    """One attempt's reduction, without the comparison against the last one."""
    if not 1 <= attempt <= len(REDUCTION_SCHEDULE):
        raise ValueError(f"attempt {attempt} is outside the schedule")
    fraction = REDUCTION_SCHEDULE[attempt - 1]
    budget = int(message.context_chars * fraction)
    reducible = [segment for segment in message.segments if segment.kind is SegmentKind.context]
    # The higher priority keeps its share first; whatever is left is split by
    # priority among the rest. `sorted` is stable, so equal priorities keep the
    # order the caller gave the files in.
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
        segments.append(_keep(segment, keep))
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


def classify_rejection(
    visible: str, *, before: str = "", seen: Mapping[str, int] | None = None
) -> Rejection | None:
    """The rejection this page is showing, if it belongs to the current attempt.

    `before` is what the page showed before this attempt was typed: a refusal
    that was already there belongs to a previous turn, and reducing because of
    it would cut the current, unrejected prompt (corpus case 8.2).

    Two things are compared, and both matter:

    - the refusal **phrases**, so an unrelated notice appearing next to an old
      refusal is not read as one (review round two);
    - how many times each phrase is on the page, so a **second identical
      refusal** is seen even when the old notice never went away. Comparing
      texts alone made that case indistinguishable from a stale one, and the
      retry schedule stopped after a single reduction (review round five).

    `seen` is the page's own counts, when the probe reports them; without it,
    occurrences are counted in `visible`, so a plain string still classifies.
    """
    # `seen` comes from the page as displayed; the comparison is normalised on
    # both sides, so case and reflowing are not a difference.
    counts = (
        {_normalise(phrase): count for phrase, count in seen.items()}
        if seen is not None
        else _counts(visible)
    )
    earlier = _counts(before)
    raised = [
        (phrase, count)
        for phrase, count in counts.items()
        if _REJECTION_START.search(phrase) and count > earlier.get(phrase, 0)
    ]
    if not raised:
        return None
    return Rejection(evidence=max(raised, key=lambda item: item[1])[0][:400])


def _counts(text: str) -> dict[str, int]:
    """How many times each too-long refusal appears in `text`.

    Whitespace is normalised, so a reflowed notice is the same notice.
    """
    counts: dict[str, int] = {}
    for match in _REJECTION_START.finditer(text):
        phrase = _normalise(_notice_at(text, match.start()))
        counts[phrase] = counts.get(phrase, 0) + 1
    return counts


def _notice_at(text: str, start: int) -> str:
    """The notice beginning at `start`, up to its end.

    It ends at a full stop, at a blank line, or at the end of the text. A
    single line break is kept: the page reflows the sentence within a notice.
    """
    rest = text[start:]
    for marker in (".", "\n\n"):
        cut = rest.find(marker)
        if cut != -1:
            rest = rest[:cut]
    return rest


def _normalise(phrase: str) -> str:
    """One refusal phrase, comparable: whitespace collapsed, lower case."""
    return " ".join(phrase.split()).lower()
