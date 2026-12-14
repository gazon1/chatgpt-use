"""The turn state machine's states, and the rules that move between them.

Nothing here knows about Chrome, `chrome-use` or the DOM: these are the states
a turn passes through and the pure rules that decide them. They are what the
failure corpus (`docs/failure-semantics-corpus.md`) is decided by, so they can
be tested without a browser — and they are the part of the old
`src/channel.rs` monolith that had to be exactly right.

The rules are transcribed from the Rust reference, not reinvented:

- `convo_drift` — fail closed when the tab is not showing the pinned chat.
- `user_turn_rose` — the evidence that a prompt was accepted, by identity when
  the page offers it and by count otherwise.
- `reattach_after` / `unpinned_page_lost` — when a lost tab is a lost tab.
- `judge_record` — when the server's record says the reply is complete.
- `classify` — what a failure says about whether the prompt was sent.
- `composer_fingerprint` — the Rust twin of the page's own fingerprint.
- `Deadline` — the one budget a turn has, and what is left of it.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum

from .errors import AppError, ErrorKind, Submitted

__all__ = [
    "LOST_POLLS_BEFORE_REATTACH",
    "UNPINNED_DIPS_BEFORE_LOST",
    "ChatLoading",
    "CloseOutcome",
    "ComposerState",
    "Deadline",
    "Fingerprint",
    "LoginProbe",
    "Observation",
    "PageReading",
    "PageState",
    "PageView",
    "ReadingKind",
    "RefreshOutcome",
    "RejectionReading",
    "SendOptions",
    "ServerTurn",
    "SubmitFailure",
    "SubmitFailureKind",
    "UserTurns",
    "classify",
    "composer_fingerprint",
    "convo_drift",
    "is_transient",
    "judge_record",
    "observe",
    "prompt_landed",
    "reattach_after",
    "strip_private_markers",
    "unpinned_page_lost",
    "user_turn_rose",
]

#: Consecutive unreadable polls before the channel reattaches to its pinned
#: conversation. One missed poll is a hiccup, not a lost tab (corpus 2.3).
LOST_POLLS_BEFORE_REATTACH = 3

#: Polls in a row the turn-one count must stay down before the page counts as
#: replaced.
UNPINNED_DIPS_BEFORE_LOST = 3

#: The blank line that separates two paragraphs of a message.
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*(?:\n[ \t]*)+")


@dataclass(frozen=True, slots=True)
class Deadline:
    """One monotonic deadline for a whole turn.

    Every operation of the turn is given what is left of it, and an expired
    deadline is an error rather than a fresh budget. The Rust reference floors
    the remainder at two seconds, so a turn that ran out of time still got two
    more seconds for every operation it had left to do — and could overrun its
    budget several times over. This port does not: the budget is the budget,
    with one named exception — the recovery grace an expired turn gets
    (`EXPIRED_RECOVERY_GRACE`), which the CLI contract states.
    """

    at: float
    budget: float

    @classmethod
    def in_seconds(cls, seconds: float) -> Deadline:
        """A deadline `seconds` from now."""
        return cls(at=time.monotonic() + seconds, budget=seconds)

    def left(self) -> float:
        """The seconds left — zero once the deadline has passed."""
        return max(0.0, self.at - time.monotonic())

    def expired(self) -> bool:
        """Is the deadline gone?"""
        return self.left() <= 0.0

    def remaining(self, what: str) -> float:
        """The seconds left for one operation — or a typed timeout.

        `what` names the operation, so the message says which one ran out of
        time. An expired deadline is never extended: the operation does not
        run at all.
        """
        left = self.left()
        if left <= 0.0:
            raise AppError(
                ErrorKind.timeout,
                f"the turn's {self.budget:.0f}s budget is spent, so {what} cannot run",
            )
        return left

    def bounded(self, high: float, what: str) -> float:
        """The seconds left for one operation, never more than `high`."""
        return min(high, self.remaining(what))


@dataclass(frozen=True, slots=True)
class SendOptions:
    """How patient the turn observation has to be.

    `stable_needed` is how many consecutive polls must show the same text
    before the reply counts as finished; `idle_limit` is the hard ceiling of
    polls that show a quiet page. The one-shot defaults confirm a reply in
    about four seconds of silence; `work` waits longer, because a working turn
    is quiet for minutes at a time.
    """

    stable_needed: int = 2
    idle_limit: int = 30

    @classmethod
    def one_shot(cls) -> SendOptions:
        """The defaults of a plain `ask`."""
        return cls(stable_needed=2, idle_limit=30)

    @classmethod
    def work(cls) -> SendOptions:
        """The defaults of `work`: minutes per turn, not seconds."""
        return cls(stable_needed=3, idle_limit=90)


@dataclass(frozen=True, slots=True)
class UserTurns:
    """The user turns the page is showing.

    `ids` is the identity of each rendered user turn (`group:<turn-key>` →
    `unit:<search-unit-key>` → a bare turn id) and `known` is every turn
    identity the page still holds, virtualized ones included. When every
    rendered turn has an identity the two are compared by identity, which is
    what makes "this turn" distinguishable from "the previous turn".
    """

    count: int = 0
    ids: tuple[str, ...] = ()
    known: tuple[str, ...] = ()
    #: The text of every identified user turn, in the order of the
    #: identities. The identity of a turn says that a turn appeared; its
    #: text says which message it is. A turn with no identity has no text
    #: here: there would be nothing to pair it with.
    texts: tuple[str, ...] = ()


def user_turn_rose(base: UserTurns, now: UserTurns) -> bool | None:
    """Did a new user turn appear since `base`?

    Three answers, not two. `True` when a new turn is established, `False`
    ONLY when a complete snapshot says that no new turn appeared, and `None`
    when the page cannot say.

    A snapshot that does not name every turn it shows may simply be missing
    the turn that appeared -- the page virtualizes its history, and a turn
    that has not rendered yet is not a turn that is not there. So an
    incomplete snapshot never says "no new turn": it says "cannot say", and
    a submit that cannot be confirmed is never sent again (review, round
    nine).

    An EMPTY snapshot is silence as well, and for the same reason: a page
    that rerenders its transcript shows nothing for a moment, and "nothing
    is shown" is not "nothing was sent". Completeness proved by two empty
    sets is completeness proved by nothing at all (review, round ten).
    """
    if now.count == 0:
        # An empty transcript cannot say that no turn appeared: the page
        # may be rerendering, and the turn that holds our prompt may be
        # exactly the one that is not on the screen yet.
        return None
    identified = len(base.ids) == base.count and len(now.ids) == now.count
    if not identified:
        # The identities are incomplete. A count that ROSE is evidence that
        # a turn appeared; a count that did not rise is not evidence that
        # none appeared, so it cannot say anything.
        return True if now.count > base.count else None
    seen = set(base.ids) | set(base.known)
    return any(turn_id not in seen for turn_id in now.ids)


def _paragraphs(text: str) -> tuple[str, ...]:
    """The message as the page shows it, paragraph by paragraph.

    The break between two paragraphs is part of the message: "one\n\ntwo"
    and "one two" are two different messages, and a message that only looks
    like ours is not ours. Inside a paragraph every run of whitespace is one
    space -- the page wraps a line its own way, and that is not a difference
    in the message.

    Nothing else is folded away -- the comparison is an equality of the
    whole message, so a turn that merely CONTAINS the message is not the
    message (PR #75 review, rounds eight and nine).
    """
    flat = text.replace("\r\n", "\n").replace("\r", "\n")
    return tuple(" ".join(part.split()) for part in _PARAGRAPH_BREAK.split(flat))


def prompt_landed(base: UserTurns, now: UserTurns, message: str) -> bool | None:
    """Did the prompt that was sent land on the page?

    True when a user turn that appeared after `base` holds exactly the
    message that was sent. False when the turns that appeared hold something
    else. None when the page cannot say -- there is no evidence either way,
    and evidence that is missing is not evidence of absence.

    A new user turn on its own proves that *something* was submitted: it may
    be a turn of another session, a prompt of another tool, or a message the
    user typed in the browser. The submit evidence is therefore bound to the
    text of the prompt (review, round four) AND to the identity of the turn
    that holds it: an OLD turn that happens to hold the same words is not the
    receipt of this prompt (review, round eight).

    Only the turns that were not there before are read: the identities of
    `base` and the identities the page already holds are the ones that were
    there before. A turn that cannot be named, a page that does not say
    which text belongs to which turn, and a page that does not name every
    turn it shows are all "cannot say": the prompt may be on the server, and
    it is never sent again on a guess.
    """
    want = _paragraphs(message)
    if not any(want):
        return None
    if len(now.ids) != len(now.texts):
        # The page does not say which text belongs to which turn.
        return None
    if len(base.ids) != base.count or len(now.ids) != now.count:
        # The page does not name every turn it shows. An identity that was
        # missing before may only now say its name, and then a turn that was
        # there before would look like a new one -- so the page cannot say
        # which turn is the receipt.
        return None
    seen = set(base.ids) | set(base.known)
    new = [text for turn_id, text in zip(now.ids, now.texts, strict=False) if turn_id not in seen]
    if not new:
        # No turn appeared at all: the prompt did not land.
        return False
    if any(not any(_paragraphs(text)) for text in new):
        # The page shows a turn whose message it does not say. It may be
        # ours, and it is not evidence that it is not.
        return None
    return any(_paragraphs(text) == want for text in new)


@dataclass(frozen=True, slots=True)
class ServerTurn:
    """What the conversation record says about the last turn."""

    done: bool = False
    text: str = ""
    finish: str | None = None
    reason: str | None = None


def judge_record(turn: ServerTurn) -> str | None:
    """The reply the record holds, or `None` when it holds no finished reply.

    A turn that was interrupted or cut off by the length limit is a failure,
    not a reply: its text is partial and must not be returned as one
    (corpus case 4.1). An unknown finish type is a normal finish.
    """
    if turn.finish in ("interrupted", "max_tokens"):
        if turn.finish == "max_tokens":
            why = "hit its length limit and was cut off"
        elif turn.reason:
            why = f"was interrupted ({turn.reason})"
        else:
            why = "was interrupted"
        raise AppError(
            ErrorKind.incomplete,
            f"ChatGPT's reply {why} before it finished; the {len(turn.text)} characters "
            "so far are partial, so they are not returned as a reply",
            submitted=Submitted.yes,
        )
    if turn.done and turn.text.strip():
        return turn.text
    return None


class SubmitFailureKind(StrEnum):
    """The two ways a submit can fail — and only two.

    `before_submit` is safe to retry once; `ambiguous` is never retried,
    because the prompt may or may not have reached ChatGPT.
    """

    before_submit = "before_submit"
    ambiguous = "ambiguous"


@dataclass(frozen=True)
class SubmitFailure(Exception):
    """A submit that failed, and what is known about it.

    It is an exception because the submit is the one step that can fail in
    two very different ways, and the caller has to tell them apart before it
    decides whether to retry.
    """

    kind: SubmitFailureKind
    message: str
    cause: AppError | None = None

    def into_error(self) -> AppError:
        """The error this failure is reported as.

        A failure before the prompt was sent keeps the error it had — it is
        still "not sent", and the classification says so. An ambiguous one is
        `submit_unknown` with `submitted: unknown` — and nothing may ever
        downgrade that to "no" (corpus case 3.1).
        """
        if self.kind is SubmitFailureKind.before_submit:
            # A failure before the prompt was sent keeps the error it had. It
            # stays untyped unless it was typed already, and the classification
            # is what turns it into "not submitted" (corpus case 3.1).
            if self.cause is not None:
                return self.cause
            return AppError(ErrorKind.error, self.message)
        if self.cause is not None and _is_typed(self.cause):
            self.cause.submitted = Submitted.unknown
            return self.cause
        detail = self.cause.message if self.cause is not None else self.message
        return AppError(
            ErrorKind.submit_unknown,
            f"the prompt may or may not have been sent: {detail}",
            submitted=Submitted.unknown,
        )


def classify(exc: BaseException, submitted: bool) -> AppError:
    """The error a failure is reported as, given what is known about the prompt.

    A typed error keeps its kind and takes `submitted` from the flag — except
    `unknown`, which nothing may downgrade. An untyped failure becomes
    `not_submitted` or `incomplete`, depending on the same flag.
    """
    phase = Submitted.yes if submitted else Submitted.no
    if isinstance(exc, AppError) and _is_typed(exc):
        if exc.submitted is not Submitted.unknown:
            exc.submitted = phase
        return exc
    if submitted:
        return AppError(
            ErrorKind.incomplete,
            f"the prompt was sent but the reply did not complete: {exc}",
            submitted=Submitted.yes,
        )
    return AppError(
        ErrorKind.not_submitted,
        f"the prompt was not sent: {exc}",
        submitted=Submitted.no,
    )


def _is_typed(exc: AppError) -> bool:
    """Is this error a typed one?

    The `error` kind is the untyped one: in the Rust reference a plain
    `anyhow` error — a `chrome-use` that exited non-zero, say — carries no
    kind, and the classification is what gives it one.
    """
    return exc.kind is not ErrorKind.error


def convo_drift(pinned: str | None, current: str | None) -> str | None:
    """Has the tab drifted off the pinned conversation?

    `None` means it is still the right chat and the turn may go ahead. A
    message means the turn must NOT proceed, and it names both chats
    (corpus case 1.3). Fail-closed by design: the multi-turn modes rely on
    the context accumulated in the pinned chat.

    A `None` pin means "not latched yet" — a fresh chat, turn one. ChatGPT
    only puts `/c/<id>` in the URL once the first turn is persisted, so there
    is nothing to be drifted from and the turn must go through (case 1.1).
    """
    if pinned is None:
        return None
    if current is None:
        return (
            f"the browser tab is no longer showing conversation {pinned} "
            "(it's on a new/blank chat) — refusing to continue the turn there."
        )
    if current == pinned:
        return None
    return (
        f"the browser tab moved to a different ChatGPT conversation "
        f"(expected {pinned}, found {current}) — this channel's context lives in "
        "the original chat. Leave the tab alone while it runs, or start a new run."
    )


def reattach_after(lost_polls: int) -> bool:
    """Have the missed polls been enough to call the tab lost?"""
    return lost_polls >= LOST_POLLS_BEFORE_REATTACH


def unpinned_page_lost(
    pinned: bool, users_now: int | None, baseline: int, dips: int
) -> tuple[bool, int]:
    """Has the unpinned page been replaced by another one?

    Without a pinned id there is nothing to reconnect to, so the only signal
    is the user-turn count staying down. Any read that is not a dip resets
    the counter. Once pinned, the count never decides.
    """
    if not pinned and users_now is not None and users_now <= baseline:
        dips += 1
    else:
        dips = 0
    return dips >= UNPINNED_DIPS_BEFORE_LOST, dips


def composer_fingerprint(text: str) -> tuple[int, int]:
    r"""The Rust twin of the page's composer fingerprint.

    A non-whitespace count plus an order-sensitive FNV-1a hash over UTF-16
    code units. Must stay equivalent to the JS: the whitespace set is
    spelled out for the same reason it is there in JavaScript —
    `str.isspace()` and JavaScript's `\s` classify U+0085 and U+FEFF
    differently, and disagreeing by one character fails an otherwise perfect
    prompt.
    """
    count = 0
    digest = 0x811C9DC5
    for code in _utf16_units(text):
        if _is_wire_ws(code):
            continue
        count += 1
        digest = ((digest ^ (code & 0xFF)) * 0x01000193) & 0xFFFFFFFF
        digest = ((digest ^ (code >> 8)) * 0x01000193) & 0xFFFFFFFF
    return count, digest


def _utf16_units(text: str) -> list[int]:
    """The UTF-16 code units of `text`, surrogate pairs included."""
    units: list[int] = []
    for char in text:
        point = ord(char)
        if point > 0xFFFF:
            point -= 0x10000
            units.append(0xD800 + (point >> 10))
            units.append(0xDC00 + (point & 0x3FF))
        else:
            units.append(point)
    return units


def _is_wire_ws(code: int) -> bool:
    """The whitespace set the page's fingerprint skips."""
    return (
        0x09 <= code <= 0x0D
        or code == 0x20
        or code == 0x85
        or code == 0xA0
        or code == 0x1680
        or 0x2000 <= code <= 0x200A
        or code == 0x2028
        or code == 0x2029
        or code == 0x202F
        or code == 0x205F
        or code == 0x3000
        or code == 0xFEFF
    )


def strip_private_markers(text: str) -> str:
    """Remove the markers the page shows but a reader never sees.

    Citation spans delimited by U+E200/U+E201 with U+E202 separators
    (`\ue200cite\ue202turn0search4\ue201`) and the occasional bare private-use
    character. Whole delimited spans go, since their contents are internal
    ids; stray private-use characters go too.
    """
    out: list[str] = []
    depth = 0
    for char in text:
        if char == "\ue200":
            depth += 1
        elif char == "\ue201":
            depth = max(0, depth - 1)
        elif depth > 0 or "\ue000" <= char <= "\uf8ff":
            continue
        else:
            out.append(char)
    collapsed = "".join(out)
    while "\n\n\n" in collapsed:
        collapsed = collapsed.replace("\n\n\n", "\n\n")
    return collapsed.rstrip()


@dataclass(frozen=True, slots=True)
class PageState:
    """One observation of the page: what it is showing right now."""

    stop: bool = False
    tool_active: bool = False
    convo: str = ""
    user_count: int = 0
    assistant_count: int = 0
    limited: bool = False
    atext: str = ""


class ReadingKind(StrEnum):
    """How one reading of the page ended.

    The Rust reference has one answer for all of these: "no state". That is
    what made a lost tab look like a quiet page — and a quiet page look like
    a page with nothing on it. The port keeps them apart:

    - `ok` — the page answered, and `state` says what it is showing.
    - `unreadable` — the page answered with nothing usable.
    - `detached` — the tab this channel was driving is gone.
    """

    ok = "ok"
    unreadable = "unreadable"
    detached = "detached"


@dataclass(frozen=True, slots=True)
class PageReading:
    """One typed observation of the page.

    `state` is what the page is showing when the reading is `ok`, and
    `None` when the page answered with nothing usable. `detail` says what
    happened when the page could not be read at all.
    """

    kind: ReadingKind = ReadingKind.ok
    state: PageState | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class RejectionReading:
    """What the page says back about the message just typed.

    One snapshot, not two loosely-related values: `counts` is the state that
    decisions are made from, and `text` is what a human reads in a message.
    Keeping them together is what stops a baseline from being rebuilt out of
    the display text while the current reading is compared by its keys — the
    two would disagree exactly when a notice is long enough to be truncated
    (PR #48 review, round six).

    `counts` is how many times each notice is on the page: the same refusal can
    appear twice — the old notice stays and the next attempt is refused with
    identical wording — and a count is the only thing that tells a new refusal
    from a stale one (issue #33).

    `rewrites` is how many times each notice was WRITTEN after the reading was
    first taken. A notice that is filled again in place leaves its count
    unchanged, so the write is what tells that refusal from the stale one it
    replaced.
    """

    text: str = ""
    counts: Mapping[str, int] = field(default_factory=dict)
    rewrites: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ChatLoading:
    """Is this chat refusing to load?

    The chat-specific temporary limit ("A temporary limit is preventing this
    chat from loading. Try again later.") is not the account-wide throttle:
    the account may serve other chats perfectly well. Issue #32 recovers
    from it, and it needs the message as it is shown — so the observation
    carries it rather than a bare flag.

    `retry` is whether the same panel offered a visible, enabled Retry: the
    only control the recovery is allowed to press, and the answer to "is
    there anything to press at all" (corpus 7.1 vs 7.2).
    """

    loading: bool = False
    message: str = ""
    retry: bool = False


class Observation(StrEnum):
    """What the page is showing, as one of the states #32 recovers between.

    The page adapter observes; the turn decides. This is the vocabulary the
    decision is written in, so the recovery policy is a mapping from an
    observation to an action and not a pile of selectors:

    - `ready` — a composer to type into.
    - `generating` — the assistant is streaming, or a tool is running.
    - `chat_loading` — the chat-specific temporary limit: this one chat will
      not load, and the account is fine.
    - `rate_limited` — the account-wide "Too many requests" throttle.
    - `login_required` — the signed-out page.
    - `blocked` — a visible dialog that is neither of the two limits.
    - `detached` — the tab this run was driving is gone.
    - `unreadable` — the page answered, with nothing usable.

    `detached` and `unreadable` are kept apart because they want different
    answers: a lost tab is reopened, while an unreadable page is only worth
    re-reading — reloading it is how a running reply gets interrupted.

    `blocked` and `detached` are the two the adapter proves positively. A
    quiet page is `ready`, never `generating`: silence is not evidence that a
    reply is still arriving (corpus 7.6), and it is not evidence that it
    stopped either — so what to do about silence is the record's business.
    """

    ready = "ready"
    generating = "generating"
    chat_loading = "chat_loading"
    rate_limited = "rate_limited"
    login_required = "login_required"
    blocked = "blocked"
    detached = "detached"
    unreadable = "unreadable"


@dataclass(frozen=True, slots=True)
class PageView:
    """One reading of the page: what it shows, and what the limit panel said.

    The observation alone is not the whole reading. A page that refuses to load
    also said whether it offered a Retry, and that answer belongs to the same
    probe: keeping it here is what lets the recovery decide from ONE reading
    instead of paying for another `chrome-use` process to ask the same question
    again (the page surface throttles on requests).
    """

    observation: Observation
    loading: ChatLoading | None = None


def is_transient(observation: Observation) -> bool:
    """Is this a page state that recovers by itself, with time or a reattach?

    The chat-loading limit and a lost tab are transient: the conversation is
    on the server and the same chat is worth going back to. A throttle is
    NOT — it is the account cooling down, and a recovery loop would only dig
    deeper (corpus 7.4). A visible dialog is not transient either: retrying it
    changes nothing, and neither is an unreadable page — it is re-read, and a
    reload is what would interrupt a reply that is still running.
    """
    return observation in (Observation.chat_loading, Observation.detached)


@dataclass(frozen=True, slots=True)
class ComposerState:
    """Is there a composer to type into, and is the page rate-limited?"""

    composer: bool = False
    limited: bool = False


@dataclass(frozen=True, slots=True)
class Fingerprint:
    """What the composer holds: a count and an order-sensitive hash."""

    n: int = 0
    h: int = 0


@dataclass(frozen=True, slots=True)
class LoginProbe:
    """What the open page is, when the composer never appeared.

    A login claim needs positive evidence: an unreadable page counts as "not
    a login page".
    """

    login: bool = False
    path: str = ""
    title: str = ""
    readable: bool = True

    def describe(self) -> str:
        """A short description for an error message."""
        if not self.readable:
            return "page unreadable"
        return f'path "{self.path}", title "{self.title}"'


class CloseOutcome(StrEnum):
    """What a close attempt proved, as the caller has to tell it apart.

    Five answers, and none of them is "probably":

    - `closed` — the tab was read back and is gone;
    - `open` — the tab is still there, or its absence could not be
      confirmed;
    - `unsupported` — the CLI cannot close one exact tab at all;
    - `timeout` — the attempt ran out of time;
    - `failed` — the command itself failed.
    """

    closed = "closed"
    open = "open"
    unsupported = "unsupported"
    timeout = "timeout"
    failed = "failed"


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    """What a connector refresh did.

    `controls` is what the page actually showed, so a miss can be finished by
    hand instead of being a dead end.
    """

    ok: bool = False
    connector: str = ""
    refresh: str = ""
    step: str = ""
    controls: tuple[str, ...] = ()


def observe(
    reading: PageReading,
    *,
    loading: ChatLoading | None = None,
    composer: ComposerState | None = None,
    login: LoginProbe | None = None,
    dialog: str = "",
) -> tuple[Observation, str]:
    """What the page is showing, and the text in the way when there is one.

    A pure mapping, so the precedence is decided once and tested without a
    browser. The order is the issue's, and it is not arbitrary:

    1. a lost tab outranks everything — nothing else can be read there;
    2. the chat-specific limit outranks the account throttle: they want
       opposite answers (recover vs. cool down), and the limit is the more
       specific claim — it is about *this* chat, and the account may be fine;
    3. the throttle outranks `ready`: a page showing "Too many requests" is
       not a page to type into, composer or no composer;
    4. a visible dialog outranks `ready`, for the same reason — it is the one
       thing a caller can act on;
    5. then the signed-out page, then generation, then the composer.
    """
    if reading.kind is ReadingKind.detached:
        return Observation.detached, reading.detail
    if loading is not None and loading.loading:
        return Observation.chat_loading, loading.message
    state = reading.state
    if (state is not None and state.limited) or (composer is not None and composer.limited):
        return Observation.rate_limited, ""
    if login is not None and login.readable and login.login:
        return Observation.login_required, login.describe()
    if dialog:
        return Observation.blocked, dialog
    if state is not None and state.stop:
        return Observation.generating, ""
    if reading.kind is ReadingKind.unreadable and composer is None:
        # Nothing usable was read, and nothing else was asked: an unreadable
        # page is not a ready one.
        return Observation.unreadable, ""
    if composer is not None and not composer.composer:
        # A composer probe is positive evidence: it looked, and there is no
        # composer. With no limit and no dialog, that is a page that did not
        # render — which a reattach fixes, and pressing keys does not.
        return Observation.detached, "the page shows no composer"
    return Observation.ready, ""
