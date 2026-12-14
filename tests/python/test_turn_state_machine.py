"""The turn state machine, and the failure corpus it decides (issue #15).

Two kinds of test live here:

- **Corpus parity.** The cases the Rust suite decides offline
  (`src/contract/corpus.rs`) are decided here too, with the same assertions.
  A case that the Python port decides differently is a behaviour change, and
  the corpus is what says a behaviour change is not allowed.
- **The state machine itself.** A fake page answers the probes; no Chrome,
  no chatgpt.com, no `chrome-use` session is ever touched.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from chatgpt_use.adapters.browser.conversation import Conversation
from chatgpt_use.adapters.browser.page import SEND_BUTTON_SELECTOR
from chatgpt_use.adapters.browser.project_ui import Creation, Membership, ProjectOutcome
from chatgpt_use.adapters.browser.turn import (
    EXPIRED_DIALOG_WINDOW,
    EXPIRED_RECOVERY_GRACE,
    EXPIRED_VERDICT_WINDOW,
    TurnRunner,
)
from chatgpt_use.domain.errors import AppError, ErrorKind, Submitted
from chatgpt_use.domain.turn import (
    LOST_POLLS_BEFORE_REATTACH,
    ChatLoading,
    CloseOutcome,
    ComposerState,
    Deadline,
    Fingerprint,
    LoginProbe,
    Observation,
    PageReading,
    PageState,
    PageView,
    ReadingKind,
    RejectionReading,
    SendOptions,
    ServerTurn,
    SubmitFailure,
    SubmitFailureKind,
    UserTurns,
    classify,
    composer_fingerprint,
    convo_drift,
    judge_record,
    prompt_landed,
    reattach_after,
    user_turn_rose,
)

# ---------------------------------------------------------------------------
# The corpus, decided offline
# ---------------------------------------------------------------------------


def test_case_1_1_an_unpinned_turn_is_not_blocked() -> None:
    """1.1 — a fresh chat has no conversation id yet, and that must not stop
    the first turn: ChatGPT only puts `/c/<id>` in the URL once the first
    turn is persisted."""
    assert convo_drift(None, None) is None
    assert convo_drift(None, "some-other-chat") is None


def test_case_1_3_a_drifted_conversation_fails_closed() -> None:
    """1.3 — the tab drifted off the pinned conversation: the turn must fail
    closed, naming both conversations, instead of answering from the wrong
    chat."""
    message = convo_drift("A", "B")
    assert message is not None
    assert "A" in message and "B" in message, message
    # A blank new chat is a drift too, not a place to continue.
    message = convo_drift("A", None)
    assert message is not None
    assert "A" in message, message


def test_case_2_3_one_miss_does_not_reattach() -> None:
    """2.3 — one failed poll is a hiccup; only a run of them means the tab is
    gone."""
    assert LOST_POLLS_BEFORE_REATTACH == 3
    assert not reattach_after(1)
    assert not reattach_after(2)
    assert reattach_after(3)


def test_case_3_1_an_ambiguous_submit_is_typed_and_never_resent() -> None:
    """3.1 — an ambiguous submit is typed as such and is never retried."""
    error = SubmitFailure(SubmitFailureKind.ambiguous, "the page did not answer").into_error()
    assert error.kind is ErrorKind.submit_unknown
    assert error.submitted is Submitted.unknown

    # A failure BEFORE the prompt was sent stays retryable: untyped, and the
    # classification is what says "not sent".
    before = SubmitFailure(SubmitFailureKind.before_submit, "the composer was gone").into_error()
    assert before.kind is ErrorKind.error
    typed = classify(before, False)
    assert typed.kind is ErrorKind.not_submitted
    assert typed.submitted is Submitted.no


def test_case_4_1_an_unfinished_turn_yields_no_reply() -> None:
    """4.1 — an unfinished turn yields no reply, so the previous turn's text is
    never scraped as this turn's answer."""
    previous = ServerTurn(done=False, text="the previous turn's text")
    assert judge_record(previous) is None

    finished = ServerTurn(done=True, text="this turn's text", finish="stop")
    assert judge_record(finished) == "this turn's text"


def test_an_interrupted_reply_is_a_failure_and_not_a_reply() -> None:
    """A turn that was interrupted or cut off is partial text, not a reply."""
    with pytest.raises(AppError) as caught:
        judge_record(ServerTurn(done=True, text="half a reply", finish="interrupted"))
    assert caught.value.kind is ErrorKind.incomplete
    assert caught.value.submitted is Submitted.yes


def test_a_new_user_turn_is_the_evidence_that_a_prompt_was_sent() -> None:
    """The composer being empty is not evidence; a new user turn is."""
    # A fresh chat.
    assert user_turn_rose(UserTurns(count=0), UserTurns(count=1, ids=("u1",), known=("u1",)))
    assert not user_turn_rose(UserTurns(count=0), UserTurns(count=0))
    # An old turn that scrolls back into view keeps its identity, and is not
    # a submit; a new one is, even when the count does not move.
    base = UserTurns(count=1, ids=("u2",), known=("u1", "u2"))
    assert not user_turn_rose(base, UserTurns(count=2, ids=("u1", "u2"), known=("u1", "u2")))
    # Without identities on both sides the count can say that MORE turns are
    # there -- and that is all it can say.
    assert user_turn_rose(UserTurns(count=2), UserTurns(count=3)) is True
    # A count that did not rise is NOT evidence that no turn appeared: the
    # turn that appeared may not have rendered yet, and a snapshot that does
    # not name every turn it shows cannot say. It says "cannot say", and a
    # submit that cannot be confirmed is never sent again (review, round
    # nine).
    assert user_turn_rose(UserTurns(count=2), UserTurns(count=2)) is None
    assert user_turn_rose(UserTurns(count=2), UserTurns(count=1)) is None
    # One side names every turn it shows and the other does not: the page
    # cannot say which turn is new either.
    assert user_turn_rose(UserTurns(count=1, ids=("u1",)), UserTurns(count=2, ids=("u1",))) is True
    assert (
        user_turn_rose(UserTurns(count=2, ids=("u1", "u2")), UserTurns(count=2, ids=("u1",)))
        is None
    )


def test_a_new_user_turn_is_the_evidence_only_when_it_holds_the_message() -> None:
    """A new turn says that *something* was submitted; its text says what."""
    base = UserTurns(count=0)
    # The new turn holds the message that was sent.
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("review this",)), "review this")
        is True
    )
    # Whitespace is not part of the message: the page renders it its own way.
    assert (
        prompt_landed(
            base, UserTurns(count=1, ids=("u1",), texts=("review\n  this",)), "review this"
        )
        is True
    )
    # The message is the WHOLE message: a turn that merely contains the words
    # is a different message, and it is not the receipt of this prompt.
    assert (
        prompt_landed(
            base,
            UserTurns(count=1, ids=("u1",), texts=("please review this later",)),
            "review this",
        )
        is False
    )
    # Whitespace is folded into a space, not dropped: "a b" is not "ab".
    assert prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("ab",)), "a b") is False
    # The turn holds somebody else's message: that is not our prompt.
    assert (
        prompt_landed(
            base, UserTurns(count=1, ids=("u1",), texts=("what is 2 + 2?",)), "review this"
        )
        is False
    )
    # The page does not say what its turns hold: there is no evidence either
    # way, and evidence that is missing is not evidence of absence.
    assert prompt_landed(base, UserTurns(count=1), "review this") is None
    # A turn that says nothing at all says nothing about the prompt either.
    assert prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("",)), "review this") is None
    # The prompt is among the turns, even if another turn came after it.
    assert (
        prompt_landed(
            base,
            UserTurns(count=2, ids=("u1", "u2"), texts=("review this", "and this")),
            "review this",
        )
        is True
    )


def test_a_message_of_several_paragraphs_is_the_receipt() -> None:
    """A prompt sent with paragraph breaks lands as the page shows it.

    The page renders a message of several paragraphs as several blocks, and
    the break between them is part of the message: "one\n\ntwo" is one
    message, and it is the message that was sent. The receipt has to be the
    WHOLE message, so the fold is the wrapping alone -- every run of
    whitespace inside a paragraph is one space -- and nothing else.
    """
    base = UserTurns(count=0)
    # The page keeps the break between the paragraphs: it is our prompt.
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("one\n\ntwo",)), "one\n\ntwo")
        is True
    )
    # The page runs the paragraphs together and says "onetwo": that is not
    # the message that was sent, and a turn that does not hold the message
    # is not the receipt of this prompt.
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("onetwo",)), "one\n\ntwo")
        is False
    )
    # The break is not a space to be dropped either: "a b" is not "ab".
    assert prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("ab",)), "a b") is False


def test_a_paragraph_break_is_not_a_space() -> None:
    """The break between two paragraphs is part of the message.

    The page shows the message as the page shows it: a message of two
    paragraphs is two paragraphs, and a message of one line is one line.
    Folding every whitespace run into a space would make "one\n\ntwo" and
    "one two" the same message -- and then a turn that holds a DIFFERENT
    message would stand in for our prompt (PR #75 review, round nine).
    """
    base = UserTurns(count=0)
    # Two paragraphs and one line are two different messages.
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("one two",)), "one\n\ntwo")
        is False
    )
    # A paragraph break is not a line break either.
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("one\ntwo",)), "one\n\ntwo")
        is False
    )
    # A line break INSIDE a paragraph is the wrapping of one paragraph, and
    # the page may wrap it its own way: that is the same message.
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("one\ntwo",)), "one\ntwo")
        is True
    )
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("one two",)), "one\ntwo") is True
    )
    # The page keeps the paragraphs, and the message keeps them: our prompt.
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("one\n\ntwo",)), "one\n\ntwo")
        is True
    )


def test_an_old_turn_is_not_the_receipt_of_this_prompt() -> None:
    """A turn that was there before says nothing about this submission."""
    # The old turn holds the very words of the prompt, and no new turn
    # appeared: the prompt did not land.
    base = UserTurns(count=1, ids=("u1",), known=("u1",), texts=("review this",))
    assert (
        prompt_landed(base, UserTurns(count=1, ids=("u1",), texts=("review this",)), "review this")
        is False
    )
    # The old turn holds the words AND a new turn came after it: the new one
    # is not ours, and the old one is not the receipt.
    now = UserTurns(count=2, ids=("u1", "u2"), texts=("review this", "somebody else's turn"))
    assert prompt_landed(base, now, "review this") is False
    # A page that does not name every turn it shows cannot say which turn is
    # the receipt: the turn that was there before may only now say its name.
    unnamed = UserTurns(count=1, ids=(), texts=("review this",))
    assert (
        prompt_landed(
            unnamed, UserTurns(count=2, ids=("u1",), texts=("review this",)), "review this"
        )
        is None
    )


# ---------------------------------------------------------------------------
# The state machine, over a fake page
# ---------------------------------------------------------------------------


class FakePage:
    """A page that answers from a script, with no browser behind it."""

    def __init__(
        self,
        *,
        reply: str = "the reply",
        convo: str = "chat-1",
        assistant_count: int = 0,
        atext: str = "",
    ) -> None:
        self.reply = reply
        self.convo = convo
        self.assistant_count = assistant_count
        self.atext = atext
        self.composer_present = True
        self.text = ""
        self.user_count = 0
        #: The text of the user turns the page shows. The submit evidence is
        #: bound to it: a turn that holds another message is not our prompt.
        self.user_texts: list[str] = []
        #: The identity of every user turn the page shows, in the same order
        #: as the texts: the receipt is bound to the identity of a NEW turn,
        #: not to the words of an old one.
        self.user_ids: list[str] = []
        self.presses = 0
        self.inserts = 0
        self.stops = 0
        self.opened: list[str] = []
        #: The profiles the navigations asked for.
        self.opened_profiles: list[str | None] = []
        #: The conversations the app's own sidebar was asked to switch to.
        self.in_place_opens: list[str] = []
        #: Whether switching through the sidebar works.
        self.in_place_open = False
        #: Whether a navigation brings the tab back to the conversation.
        self.navigation_switches = True
        #: What the conversation record holds about the last turn.
        self.final_turn: ServerTurn | None = None
        #: What the page says back about the typed message (issue #33).
        self.rejection_text: str | Callable[[], str] = ""
        #: How many times each notice is on the page.
        self.rejection_counts: dict[str, int] = {}
        #: Which notices were written again since the reading before.
        self.rejection_rewrites: dict[str, int] | Callable[[], dict[str, int]] = {}
        self.rejection_error: BaseException | None = None
        #: The image paths the turn uploaded.
        self.uploaded: list[str] = []
        #: What was typed as keystrokes (the app mention, never the message).
        self.typed: list[str] = []
        #: How many mention rows carry the app's title.
        self.mention_count = 1
        #: Whether the chosen app shows up as a composer pill.
        self.pill_present = True
        #: The tiles the composer already holds, and what stamping returns.
        self.upload_tiles = 0
        self.tag_upload_result = True
        self.tagged: list[bool] = []
        self.upload_error: AppError | None = None
        #: A selector whose click is cancelled (issue: ladder must stop).
        self.click_cancels: str | None = None
        #: Whether the synthetic Enter dispatch is cancelled.
        self.dispatch_cancels = False
        #: Whether the send button does nothing (as it does once generating).
        self.inert_send_button = False
        #: Set to make the next insert fail.
        self.insert_error: AppError | None = None
        #: Set to make the next Enter press fail.
        self.press_error: AppError | None = None
        #: Set to make the submit land without a reply coming back.
        self.reply_on_submit = True
        #: Set to make the page answer with something else than an exception.
        self.press_raises: BaseException | None = None
        #: Set to make the page raise something that is not an AppError.
        self.user_turns_raises: BaseException | None = None
        #: Set to make every read of the user turns fail.
        self.user_turns_error: AppError | None = None
        #: Set to make the page's state unreadable — the page answers, but
        #: with nothing usable.
        self.unreadable_state = False
        #: What the chat-specific load-limit probe answers (corpus section 7).
        self.limit = ChatLoading()
        #: Whether the limit's own Retry makes the chat load.
        self.retry_works = False
        #: How often the limit was probed, and how often its Retry was pressed.
        self.limit_probes = 0
        self.retries = 0
        #: Set to make the page report the account-wide "Too many requests".
        self.rate_limited = False
        #: What happens when the app's own sidebar link switches conversations.
        self.on_in_place_open: Callable[[], None] | None = None
        #: The state the page shows from the moment the prompt was sent; the
        #: argument counts the reads since then.
        self.after_submit: Callable[[int], PageState] | None = None
        #: The user turns the page SHOWS, as a function of the reads since
        #: the prompt was sent: a submit whose receipt shows up late.
        self.visible_users: Callable[[int], UserTurns] | None = None
        #: Set to make the Enter press succeed without a new user turn: the
        #: page swallowed the key (corpus case 3.2).
        self.swallow_enter = False
        #: Set to make the page keep the message in the composer after it
        #: was sent: the composer that still holds the message is the
        #: evidence that the press did NOT send it (review, round ten).
        self.keep_composer = False
        #: Set to make somebody type and send this message in the browser
        #: while our press does nothing: the turn that appears is not ours,
        #: and it looks exactly like ours (review, round ten).
        self.hand_submits: str | None = None
        #: The selectors the turn clicked.
        self.clicks: list[str] = []
        #: How many synthetic Enters were dispatched.
        self.dispatches = 0
        #: How many prompts actually reached the server. A second submit of
        #: the same prompt is a duplicate, and a paid one.
        self.prompts_sent = 0
        #: How long the typing of the message takes.
        self.insert_delay = 0.0
        #: How long the Enter press takes before the browser gives up.
        self.press_delay = 0.0
        #: How long the page takes to answer once the prompt was sent.
        self.hang_after_submit = 0.0
        #: Every timeout the page was asked for.
        self.timeouts: list[float] = []
        #: The state the page shows, as a function of nothing — a scripted
        #: page, for the cases the corpus is about (a page that is busy, a
        #: page that is gone).
        self.state_hook: Callable[[], PageState] | None = None
        #: How many reads after the submit report a LOST TAB (corpus cases
        #: 2.1, 5.3).
        self.detached_reads = 0
        #: How many reads of the user turns after the submit fail because the
        #: tab is gone (corpus case 3.4).
        self.detached_user_reads = 0
        #: Set to make the FIRST read of the user turns fail because the tab
        #: is gone — another process closed the browser before the turn
        #: started (corpus case 5.2).
        self.detached_baseline = False
        #: How many fresh chats the app was asked for.
        self.new_chats = 0
        #: Set when a navigation does not bring the tab back to the
        #: conversation — the conversation was deleted server-side (corpus
        #: case 1.4).
        self.navigation_lands_blank = False
        #: Set to make the conversation record burn the whole window it was
        #: given without answering (the recovery grace of an expired turn).
        self.server_final_sleeps = False
        #: The same for the blocking-dialog probe.
        self.blocking_dialog_sleeps = False
        #: Set to make the record read fail (a cancel, a timeout, a broken
        #: page).
        self.server_final_error: AppError | None = None
        #: The same for the blocking-dialog probe.
        self.blocking_dialog_error: AppError | None = None
        #: Set to make the navigation to a conversation fail.
        self.open_error: AppError | None = None
        self._reads = 0
        self._user_reads = 0
        self._sent = False

    # -- the probes the state machine asks for ------------------------------

    async def composer(self, timeout: float) -> ComposerState:
        self.timeouts.append(timeout)
        return ComposerState(composer=self.composer_present, limited=self.rate_limited)

    async def state(self, timeout: float) -> PageReading:
        self.timeouts.append(timeout)
        if self.hang_after_submit and self._sent:
            # The browser does not answer within the time it was given.
            await asyncio.sleep(min(timeout, self.hang_after_submit))
            raise AppError(ErrorKind.timeout, "chrome-use eval timed out")
        if self.state_hook is not None:
            return PageReading(kind=ReadingKind.ok, state=self.state_hook())
        if self._sent and self.detached_reads > 0:
            # The tab this run was driving is gone.
            self.detached_reads -= 1
            return PageReading(
                kind=ReadingKind.detached,
                detail="the tab this command was driving is gone",
            )
        if self.after_submit is not None and self._sent:
            self._reads += 1
            return PageReading(kind=ReadingKind.ok, state=self.after_submit(self._reads))
        if self.unreadable_state:
            return PageReading(kind=ReadingKind.unreadable)
        return PageReading(
            kind=ReadingKind.ok,
            state=PageState(
                convo=self.convo,
                user_count=self.user_count,
                assistant_count=self.assistant_count,
                atext=self.atext,
            ),
        )

    async def chat_loading(self, timeout: float) -> ChatLoading:
        self.limit_probes += 1
        return self.limit

    async def click_retry(self, timeout: float) -> ChatLoading:
        self.retries += 1
        probe = self.limit
        if self.retry_works:
            # The click clears the limit and the page becomes usable.
            self.limit = ChatLoading()
            self.composer_present = True
        return ChatLoading(loading=probe.loading, message=probe.message, retry=True)

    async def user_turns(self, timeout: float) -> UserTurns:
        self.timeouts.append(timeout)
        if self.user_turns_error is not None:
            raise self.user_turns_error
        if self.detached_baseline:
            # Another process closed the browser before the turn started.
            self.detached_baseline = False
            raise _detached_error()
        if self._sent:
            self._user_reads += 1
            if self.user_turns_raises is not None:
                raise self.user_turns_raises
            if self.detached_user_reads > 0:
                # The tab went away between Enter and the receipt.
                self.detached_user_reads -= 1
                raise _detached_error()
            if self.visible_users is not None:
                return self.visible_users(self._user_reads)
        return UserTurns(
            count=self.user_count,
            ids=tuple(self.user_ids),
            known=tuple(self.user_ids),
            texts=tuple(self.user_texts),
        )

    async def fingerprint(self, timeout: float) -> Fingerprint:
        self.timeouts.append(timeout)
        count, digest = composer_fingerprint(self.text)
        return Fingerprint(n=count, h=digest)

    async def login(self, timeout: float) -> LoginProbe:
        return LoginProbe()

    async def rejection(self, timeout: float) -> RejectionReading:
        """What the page says back about the message just typed."""
        if self.rejection_error is not None:
            raise self.rejection_error
        text = self.rejection_text
        if not isinstance(text, str):
            return RejectionReading(text=text(), counts={})
        raw = self.rejection_rewrites
        rewrites = dict(raw) if isinstance(raw, dict) else raw()
        return RejectionReading(
            text=text,
            counts=dict(self.rejection_counts),
            rewrites=dict(rewrites),
        )

    async def tag_upload(self, timeout: float) -> bool:
        self.tagged.append(True)
        return self.tag_upload_result

    async def upload_state(self, names: Sequence[str], timeout: float) -> Mapping[str, Any]:
        return {
            "form": self.tag_upload_result,
            "tiles": self.upload_tiles,
            "uploading": 0,
            "failed": 0,
        }

    async def upload(self, paths: Sequence[str], timeout: float) -> None:
        if self.upload_error is not None:
            raise self.upload_error
        self.uploaded.extend(paths)
        self.upload_tiles = len(self.uploaded)

    async def blocking_dialog(self, timeout: float) -> str:
        if self.blocking_dialog_error is not None:
            raise self.blocking_dialog_error
        if self.blocking_dialog_sleeps:
            # The probe burns the whole window it was given.
            await asyncio.sleep(timeout)
        return ""

    async def last_assistant(self, timeout: float) -> str:
        return self.reply

    async def convo_id(self, timeout: float) -> str:
        return self.convo

    async def insert_text(self, text: str, timeout: float) -> bool:
        self.inserts += 1
        self.timeouts.append(timeout)
        if self.insert_delay:
            await asyncio.sleep(self.insert_delay)
        if self.insert_error is not None:
            error, self.insert_error = self.insert_error, None
            raise error
        self.text += text
        return True

    async def clear_composer(self, timeout: float) -> bool:
        self.text = ""
        return True

    async def dispatch_enter(self, timeout: float) -> bool:
        self.dispatches += 1
        if self.dispatch_cancels:
            raise AppError(ErrorKind.cancelled, "cancelled while pressing Enter")
        if self.prompts_sent == 0:
            # The synthetic Enter submits only while the prompt is not on the
            # server yet; afterwards it is inert.
            self._submit()
        return True

    async def click(self, selector: str, timeout: float) -> None:
        self.clicks.append(selector)
        if self.click_cancels is not None and selector == self.click_cancels:
            raise AppError(ErrorKind.cancelled, "cancelled while clicking send")
        if (
            selector == SEND_BUTTON_SELECTOR
            and self.prompts_sent == 0
            and not self.inert_send_button
        ):
            # The send button submits the prompt — but only while the prompt
            # is not on the server. Once it is, the button has become the
            # stop button, and clicking it would stop the reply.
            self._submit()
        return None

    async def click_stop(self, timeout: float) -> bool:
        self.stops += 1
        return True

    async def project_ready(self, gizmo_id: str, timeout: float) -> bool:
        return True

    async def press(self, key: str, timeout: float, selector: str | None = None) -> None:
        self.presses += 1
        self.timeouts.append(timeout)
        if self.press_delay:
            # The browser takes too long, and the Enter may or may not have
            # reached the page.
            await asyncio.sleep(self.press_delay)
            raise AppError(ErrorKind.timeout, "chrome-use press timed out")
        if self.press_raises is not None:
            raise self.press_raises
        if self.press_error is not None:
            raise self.press_error
        if self.swallow_enter:
            # The page swallowed the key: the press worked, but no user turn
            # appeared (corpus case 3.2).
            if self.hand_submits is not None:
                self._hand_submit(self.hand_submits)
            return
        if not self.text:
            # An Enter with an empty composer submits nothing: in the
            # connector flow it chooses the app in the mention menu.
            return
        self._submit()

    async def type_text(self, text: str, timeout: float) -> None:
        self.typed.append(text)
        self.timeouts.append(timeout)

    async def mention_menu(self, name: str, timeout: float) -> Mapping[str, Any]:
        self.timeouts.append(timeout)
        return {"titles": [name], "count": self.mention_count, "highlighted": True}

    async def connector_pill(self, name: str, timeout: float) -> Mapping[str, Any]:
        self.timeouts.append(timeout)
        return {"ok": self.pill_present, "pills": [name] if self.pill_present else []}

    async def new_chat_in_place(self, timeout: float) -> bool:
        self.new_chats += 1
        return True

    async def open_convo_in_place(self, convo_id: str, timeout: float) -> bool:
        self.in_place_opens.append(convo_id)
        if self.in_place_open:
            self.convo = convo_id
            if self.on_in_place_open is not None:
                self.on_in_place_open()
        return self.in_place_open

    async def open_project_in_place(self, gizmo_id: str, timeout: float) -> bool:
        return True

    async def ensure_project(self, name: str, timeout: float) -> ProjectOutcome:
        return ProjectOutcome(creation=Creation.NOT_CREATED)

    async def find_project(self, name: str, timeout: float) -> str | None:
        return None

    async def verify_membership(self, convo_id: str, name: str, timeout: float) -> Membership:
        return Membership.MEMBER

    async def server_final(self, convo_id: str, timeout: float) -> ServerTurn | None:
        if self.server_final_error is not None:
            raise self.server_final_error
        if self.server_final_sleeps:
            # The record burns the whole window it was given and answers
            # nothing: the recovery grace of an expired turn, at full cost.
            await asyncio.sleep(timeout)
            return None
        return self.final_turn

    async def dismiss_dialog(self, timeout: float) -> bool:
        return True

    async def open(self, url: str, timeout: float, *, profile: str | None = None) -> None:
        self.opened.append(url)
        self.opened_profiles.append(profile)
        if self.open_error is not None:
            raise self.open_error
        if "/c/" in url and self.navigation_switches and not self.navigation_lands_blank:
            # A navigation to a conversation shows that conversation.
            self.convo = url.rsplit("/c/", 1)[1]

    async def close(self, timeout: float) -> CloseOutcome:
        return CloseOutcome.closed

    async def close_owned(self, timeout: float) -> CloseOutcome:
        return CloseOutcome.closed

    # -- the script ---------------------------------------------------------

    def _submit(self) -> None:
        self._sent = True
        self.prompts_sent += 1
        self.user_count += 1
        self.user_ids.append(f"u{self.user_count}")
        self.user_texts.append(self.text)
        # The page takes the message out of the composer when it sends it:
        # the composer that still holds the message is the evidence that
        # the press did NOT send it (review, round ten).
        if not self.keep_composer:
            self.text = ""
        if not self.reply_on_submit:
            return
        self.assistant_count += 1
        self.atext = self.reply

    def _hand_submit(self, text: str) -> None:
        """Somebody typed and sent a message in the browser.

        Not our prompt: the composer still holds what we typed, our prompt
        counter does not move, and the turn that appears holds the very
        words we sent (review, round ten).
        """
        self.user_count += 1
        self.user_ids.append(f"h{self.user_count}")
        self.user_texts.append(text)


def _detached_error() -> AppError:
    """The error chrome-use raises when it lost the tab it was driving.

    The wording is the browser's own: the port recognises it and answers it
    the way the reference does — the conversation is on the server, so the tab
    can be reopened.
    """
    return AppError(
        ErrorKind.error,
        'chrome-use ["open"] failed (exit 1): the tab this command was driving is gone',
    )


def _runner(page: FakePage, **kwargs: object) -> TurnRunner:
    """A turn runner over a fake page.

    The poll interval is small but not zero: a poll loop that never yields
    would starve the event loop, and the test that lets a reply arrive while
    the turn is watching would never see it.
    """
    conversation = Conversation(page)
    return TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        **kwargs,  # ty: ignore[invalid-argument-type]
    )


def test_a_turn_submits_the_message_and_returns_the_reply() -> None:
    page = FakePage()
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert runner.submitted is True
    # The message that was sent, and the composer that the page emptied:
    # a composer that still holds the message is the evidence that the
    # press did NOT send it (review, round ten).
    assert page.user_texts == ["hello"]
    assert page.text == ""
    assert page.presses == 1


def test_an_ambiguous_submit_is_typed_and_never_retried() -> None:
    """The prompt may or may not be on the server: it is never resent."""
    page = FakePage()
    page.press_error = AppError(ErrorKind.error, "the page did not answer")
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    assert page.presses == 1


def test_an_incomplete_snapshot_does_not_send_the_prompt_again() -> None:
    """A page that cannot say whether a turn appeared stops the ladder.

    The page shows five user turns and names none of them. The Enter was
    pressed and the prompt may be on the server -- but the turn that holds
    it has not rendered yet, so the count is still five. A snapshot like
    that cannot say that no turn appeared, and a ladder that cannot say
    does not send the prompt a second time (PR #75 review, round nine).
    """
    page = FakePage()
    page.user_count = 5
    # Every read after the submit shows the same five unnamed turns: the
    # turn that holds our prompt has not rendered yet.
    page.visible_users = lambda reads: UserTurns(count=5, ids=(), known=(), texts=())
    runner = _runner(page, submit_windows=(0.2, 0.2, 0.2))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    # The Enter was pressed once, and nothing else: no send button, no
    # second Enter. The prompt may be on the server.
    assert page.presses == 1
    assert SEND_BUTTON_SELECTOR not in page.clicks


def test_the_receipt_cannot_tell_our_prompt_from_a_message_typed_by_hand() -> None:
    """What the receipt proves, and what it cannot prove.

    A new turn that holds exactly the message that was sent is the receipt
    of a submit -- and it looks exactly the same when a person types the
    same words in the browser. The turn cannot tell the two apart; the
    composer can: a press that sent the message took it out of the composer.

    So the turn that appeared holds our words while the composer still holds
    them too: our press did nothing, the turn is somebody else's, and the
    submit is reported as UNKNOWN -- not as ours. The prompt is sent once,
    and the ambiguity never becomes a second prompt (PR #75 review, rounds
    nine and ten).
    """
    page = FakePage()
    # Our press did nothing: the page swallowed the key, and the composer
    # still holds the message that was typed.
    page.swallow_enter = True
    # And a turn with the very same words appeared -- typed by a hand, in the
    # same tab, in the same seconds.
    page.hand_submits = "hello"
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    # One press, and no prompt of ours: the turn that appeared is not ours.
    assert page.prompts_sent == 0
    assert page.presses == 1


def test_an_empty_transcript_does_not_send_the_prompt_again() -> None:
    """A page that shows no user turn at all cannot say that nothing was sent.

    The conversation is fresh: the transcript shows nothing, the Enter was
    pressed, and the turn that holds the prompt has not rendered yet. Two
    empty sets are not evidence of anything -- completeness proved by
    nothing is not completeness, and a transcript that rerenders shows
    nothing for a moment (PR #75 review, round ten).
    """
    page = FakePage()
    page.visible_users = lambda reads: UserTurns(count=0, ids=(), known=(), texts=())
    runner = _runner(page, submit_windows=(0.2, 0.2, 0.2))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    # The Enter was pressed once, and nothing else: no send button, no
    # second Enter. The prompt may be on the server.
    assert page.presses == 1
    assert SEND_BUTTON_SELECTOR not in page.clicks
    assert page.prompts_sent == 1


def test_a_transcript_that_lost_its_turns_does_not_send_the_prompt_again() -> None:
    """A transcript that lost its turns is not a transcript that is empty.

    Three turns were on the page before the Enter; after it the page shows
    none. That is not evidence that nothing was sent -- it is evidence that
    the page is rerendering -- so the prompt is not sent again (PR #75
    review, round ten).
    """
    page = FakePage()
    page.user_count = 3
    page.user_ids = ["u1", "u2", "u3"]
    page.user_texts = ["one", "two", "three"]
    page.visible_users = lambda reads: UserTurns(count=0, ids=(), known=(), texts=())
    runner = _runner(page, submit_windows=(0.2, 0.2, 0.2))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    assert page.presses == 1
    assert SEND_BUTTON_SELECTOR not in page.clicks
    assert page.prompts_sent == 1


def test_a_failure_before_the_submit_is_retried_once() -> None:
    """The tab can vanish between turns; the conversation is still on the
    server, so the turn reconnects and tries once more."""
    page = FakePage()
    page.insert_error = AppError(ErrorKind.error, "the composer was gone")
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.inserts == 2
    assert runner.submitted is True


def test_a_drifted_conversation_fails_closed_before_anything_is_typed() -> None:
    page = FakePage(convo="chat-B")
    # Neither the sidebar nor a navigation brings the tab back to our chat.
    page.in_place_open = False
    page.navigation_switches = False
    conversation = Conversation(page)
    conversation.latch("chat-A")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    message = caught.value.message
    assert "chat-A" in message and "chat-B" in message, message
    assert runner.submitted is False
    assert page.inserts == 0


def test_an_unfinished_turn_yields_no_reply() -> None:
    """The previous turn's text is never scraped as this turn's answer — not
    even while the page is visibly generating."""
    page = FakePage(
        reply="the previous turn's text",
        assistant_count=1,
        atext="the previous turn's text",
    )
    page.reply_on_submit = False

    def after_submit(reads: int) -> PageState:
        # The page is generating: the stop button is there, and the only text
        # on it is the PREVIOUS turn's.
        return PageState(convo="chat-1", user_count=1, assistant_count=1, stop=True)

    page.after_submit = after_submit
    runner = _runner(page, options=SendOptions(stable_needed=2, idle_limit=30))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.5))

    assert caught.value.kind is ErrorKind.incomplete
    assert runner.submitted is True


def test_case_4_3_a_quiet_but_generating_reply_is_not_a_timeout() -> None:
    """A page that is generating says so: the turn waits for the generation
    instead of failing on the quiet page (corpus case 4.3)."""
    page = FakePage()
    page.reply_on_submit = False
    generating_until = [0.0]

    def after_submit(reads: int) -> PageState:
        if generating_until[0] == 0.0:
            generating_until[0] = time.monotonic() + 0.3
        if time.monotonic() < generating_until[0]:
            # The page is generating: the stop button is there, and the text
            # does not change at all.
            return PageState(convo="chat-1", user_count=1, stop=True)
        # The generation is over, and the reply is there.
        return PageState(convo="chat-1", user_count=1, assistant_count=1, atext=page.reply)

    page.after_submit = after_submit
    runner = _runner(page, options=SendOptions(stable_needed=2, idle_limit=30))

    started = time.monotonic()
    reply = asyncio.run(runner.run("hello", budget=30.0))
    elapsed = time.monotonic() - started

    assert reply == "the reply"
    assert runner.submitted is True
    # The turn waited for the generation rather than calling it a timeout.
    assert elapsed >= 0.3, "the turn gave up while the page was still generating"


# ---------------------------------------------------------------------------
# The submit ladder, once Enter has been pressed
# ---------------------------------------------------------------------------


def test_a_failure_after_enter_is_an_ambiguous_submit() -> None:
    """Whatever went wrong after Enter, the prompt may be on the server: the
    turn is typed as an ambiguous submit and the prompt is never resent."""
    page = FakePage()
    page.user_turns_raises = RuntimeError("the page went away")
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.submit_unknown
    assert caught.value.submitted is Submitted.unknown
    assert page.presses == 1


def test_a_failure_after_enter_is_never_retried() -> None:
    """An ambiguous submit is not retried — the prompt may already be there."""
    page = FakePage()
    page.user_turns_raises = RuntimeError("the page went away")
    runner = _runner(page)

    with pytest.raises(AppError):
        asyncio.run(runner.run("hello", budget=30.0))

    assert page.presses == 1
    assert page.inserts == 1


def test_a_page_that_stops_answering_stops_the_ladder() -> None:
    """The page stopped answering after Enter: the prompt may be on the
    server, so the ladder does not take another rung — a second submit would
    post the same paid prompt twice."""
    page = FakePage()
    page.user_turns_raises = AppError(ErrorKind.timeout, "chrome-use eval timed out")
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert page.prompts_sent == 1
    assert SEND_BUTTON_SELECTOR not in page.clicks
    assert page.dispatches == 0


def test_a_page_that_cannot_be_read_never_types_anything() -> None:
    """The baseline read failed: a page that cannot be read is not a page
    with nothing on it, so nothing is typed and nothing is sent."""
    page = FakePage()
    page.user_turns_error = AppError(ErrorKind.timeout, "chrome-use eval timed out")
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.timeout
    assert page.inserts == 0
    assert page.presses == 0
    assert page.prompts_sent == 0


def test_case_3_2_a_swallowed_enter_falls_back_to_the_send_button() -> None:
    """The page swallowed the Enter key: the send button is the next rung of
    the ladder, and the prompt is sent exactly once (corpus case 3.2)."""
    page = FakePage()
    page.swallow_enter = True
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.prompts_sent == 1
    assert page.user_count == 1
    assert SEND_BUTTON_SELECTOR in page.clicks
    # The send button was clicked once — and no second Enter was sent.
    assert page.clicks.count(SEND_BUTTON_SELECTOR) == 1
    assert page.dispatches == 0


def test_case_3_3_the_send_button_is_inert_once_the_prompt_is_on_the_server() -> None:
    """The prompt landed, but the page never rendered the user turn: every
    rung that would send again is left alone, and the prompt is posted once
    (corpus case 3.3).

    The reference took every rung and relied on the page: once the prompt is
    on the server, the send button has become the stop button. The port does
    not need that trust: the composer says that the page has taken the
    message, and a rung that sends again is not taken at all (review, round
    ten; `docs/contract/BASELINE.md` names the deviation).
    """
    page = FakePage()
    page.visible_users = lambda reads: UserTurns(count=0)
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert page.prompts_sent == 1
    assert page.user_count == 1
    # The ladder did NOT click the send button and did NOT dispatch a
    # fallback Enter: the page had taken the message, and the prompt is not
    # sent again on a guess.
    assert SEND_BUTTON_SELECTOR not in page.clicks
    assert page.dispatches == 0


def test_a_new_user_turn_that_holds_another_message_is_not_a_submit() -> None:
    """A turn that is not our prompt is not a receipt for our prompt.

    Somebody else's turn may appear while the prompt is sent -- another
    session, another tool, a message typed in the browser. The submit is
    then not confirmed: the outcome says so, and the prompt is not sent a
    second time to find out.
    """
    page = FakePage()
    page.visible_users = lambda reads: UserTurns(
        count=1, ids=("u1",), texts=("somebody else's turn",)
    )
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert page.prompts_sent == 1


def test_a_user_turn_the_page_does_not_read_is_not_a_receipt_either() -> None:
    """A turn whose text the page does not show confirms nothing.

    The turn may be our prompt and it may not be: the submit is unknown, and
    it is never repeated on the strength of a turn nobody read.
    """
    page = FakePage()
    page.visible_users = lambda reads: UserTurns(count=1)
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert page.prompts_sent == 1


def test_an_old_turn_that_holds_the_same_words_is_not_a_receipt() -> None:
    """A turn that was there before says nothing about this submission.

    The old turn holds the very words of the prompt, and the turn that
    appeared after it holds something else: the receipt is not there, so
    the prompt is not sent a second time to find out.
    """
    page = FakePage()
    # The page already shows one turn, holding the words of the prompt.
    page.user_count = 1
    page.user_ids = ["u1"]
    page.user_texts = ["hello"]
    page.visible_users = lambda reads: UserTurns(
        count=2, ids=("u1", "u2"), texts=("hello", "somebody else's turn")
    )
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert page.prompts_sent == 1


# ---------------------------------------------------------------------------
# The cancel
# ---------------------------------------------------------------------------


def test_a_cancel_stops_the_reply_of_our_own_conversation() -> None:
    """The stop button is pressed when the tab provably shows our chat, and
    the cancel is reported as `cancelled` only once the record confirms it."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    page.final_turn = ServerTurn(done=True, text="half a reply", finish="interrupted")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: True,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled
    assert caught.value.submitted is Submitted.yes
    assert page.stops == 1


def test_a_cancel_never_stops_a_reply_that_is_not_ours() -> None:
    """The conversation has no id yet, so the tab cannot be proven to be
    showing ours: the stop button is left alone."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    conversation = Conversation(page)
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: True,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancel_requested
    assert caught.value.submitted is Submitted.yes
    assert page.stops == 0
    # The id on the tab is not latched: it is not ours to claim.
    assert conversation.convo_id is None


def test_a_cancel_on_a_drifted_tab_does_not_stop_the_other_reply() -> None:
    """The tab moved to another chat while the turn was running: pressing
    stop there would stop somebody else's reply."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False

    def after_submit(reads: int) -> PageState:
        page.convo = "chat-B"
        return PageState(convo="chat-B", user_count=1)

    page.after_submit = after_submit
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: True,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancel_requested
    assert page.stops == 0


# ---------------------------------------------------------------------------
# The reconnect
# ---------------------------------------------------------------------------


def test_a_drifted_tab_is_steered_back_through_the_sidebar() -> None:
    """The app's own link is the cheap way back: no navigation, no reload."""
    page = FakePage(convo="chat-B")
    page.in_place_open = True
    conversation = Conversation(page)
    conversation.latch("chat-A")

    asyncio.run(conversation.verify(Deadline.in_seconds(30.0)))

    assert page.in_place_opens == ["chat-A"]
    assert page.opened == []


def test_a_drifted_tab_falls_back_to_a_navigation() -> None:
    """When the sidebar does not work, the conversation is opened by URL."""
    page = FakePage(convo="chat-B")
    page.in_place_open = False
    conversation = Conversation(page)
    conversation.latch("chat-A")

    asyncio.run(conversation.verify(Deadline.in_seconds(30.0)))

    assert page.opened == ["https://chatgpt.com/c/chat-A"]
    assert page.opened_profiles == [None]


def test_a_lost_tab_is_reattached_and_the_turn_continues_without_resending() -> None:
    """The tab was replaced while the reply was generating: the conversation
    is reopened and the turn keeps observing — the prompt is never sent
    twice."""
    page = FakePage(convo="chat-1")
    page.in_place_open = True
    page.reply_on_submit = False

    def after_submit(reads: int) -> PageState:
        if reads <= 2:
            return PageState(convo="chat-1", user_count=1)
        if reads <= 5:
            # The tab is showing another chat: our view of the turn is lost.
            return PageState(convo="chat-other", user_count=1)
        # The tab is back, and the reply is there.
        return PageState(convo="chat-1", user_count=1, assistant_count=1, atext="the reply")

    page.after_submit = after_submit
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.presses == 1
    assert page.inserts == 1
    assert page.in_place_opens == ["chat-1"]
    assert page.opened == []


# ---------------------------------------------------------------------------
# The turn's deadline
# ---------------------------------------------------------------------------


def test_the_turns_operations_share_one_budget() -> None:
    """Every operation of a turn gets what is left of the turn's budget, not
    the budget itself: the Rust reference hands out the whole budget again
    for every operation, and a turn can overrun it several times over."""
    page = FakePage()
    runner = _runner(page)

    asyncio.run(runner.run("hello", budget=5.0))

    assert page.timeouts
    assert max(page.timeouts) <= 5.0
    # The last operation was given less than the first one: the budget ran
    # down while the turn was working.
    assert page.timeouts[-1] < page.timeouts[0]


def test_a_turn_with_no_budget_left_never_types_anything() -> None:
    """The budget was gone before the turn started: nothing is typed, and the
    run is a timeout."""
    page = FakePage()
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.0))

    assert caught.value.kind is ErrorKind.timeout
    assert runner.submitted is False
    assert page.inserts == 0
    assert page.presses == 0


def test_a_budget_that_runs_out_while_typing_sends_nothing() -> None:
    """The budget ran out before Enter was pressed: nothing was sent, so this
    is a timeout and not an ambiguous submit."""
    page = FakePage()
    page.insert_delay = 0.2
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.05))

    assert caught.value.kind is ErrorKind.timeout
    assert runner.submitted is False
    assert page.presses == 0


def test_a_budget_that_runs_out_after_enter_is_an_ambiguous_submit() -> None:
    """The prompt may or may not be on the server: the submit stays unknown,
    and the kind of the failure is kept."""
    page = FakePage()
    page.press_delay = 0.2
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        # The budget has to be above the floor of the browser adapter: a
        # press that starts below it is not started at all, and then nothing
        # was sent (review, round eleven).
        asyncio.run(runner.run("hello", budget=0.2))

    assert caught.value.kind is ErrorKind.timeout
    assert caught.value.submitted is Submitted.unknown
    assert page.presses == 1


def test_a_budget_that_runs_out_while_watching_the_reply_is_incomplete() -> None:
    """The prompt was sent, so the turn cannot say "not sent": it is
    incomplete."""
    page = FakePage()
    page.hang_after_submit = 5.0
    runner = _runner(page)

    started = time.monotonic()
    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.2))
    elapsed = time.monotonic() - started

    assert caught.value.kind is ErrorKind.incomplete
    assert runner.submitted is True
    assert elapsed < 2.0, "the turn waited for a budget it no longer had"


# ---------------------------------------------------------------------------
# The cancel, while the prompt is still being prepared
# ---------------------------------------------------------------------------


def test_a_cancel_while_the_composer_is_being_filled_stops_the_turn() -> None:
    """A cancellation is not a recoverable preparation failure.

    The user asked to stop, so the turn stops — with time left in its budget
    or not. It does not reconnect, and it does not type or send the prompt
    again.
    """
    page = FakePage()
    page.insert_error = AppError(ErrorKind.cancelled, "the run was cancelled")
    runner = _runner(page, cancelled=lambda: True)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled
    # The composer was filled once, and never again.
    assert page.inserts == 1
    assert page.presses == 0
    assert page.prompts_sent == 0
    # And the turn did not reconnect to the conversation.
    assert page.opened == []
    assert page.in_place_opens == []
    assert page.new_chats == 0


def test_a_cancel_that_arrives_with_a_failing_composer_is_not_a_retry() -> None:
    """A preparation failure while the user is cancelling is a cancellation.

    The failure would be retryable on its own — the tab can vanish between
    turns — but a retry would type and send the prompt the user wanted to
    stop.
    """
    page = FakePage()
    page.insert_error = AppError(ErrorKind.error, "the composer was gone")
    runner = _runner(page, cancelled=lambda: True)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled
    assert page.inserts == 1
    assert page.presses == 0
    assert page.opened == []
    assert page.in_place_opens == []
    assert page.new_chats == 0


# ---------------------------------------------------------------------------
# The recovery grace of an expired turn
# ---------------------------------------------------------------------------


def test_the_recovery_grace_is_the_sum_of_its_two_windows() -> None:
    """The grace is a named policy, not an overrun of the budget."""
    assert EXPIRED_RECOVERY_GRACE == EXPIRED_VERDICT_WINDOW + EXPIRED_DIALOG_WINDOW
    assert EXPIRED_VERDICT_WINDOW == 30.0
    assert EXPIRED_DIALOG_WINDOW == 10.0
    assert EXPIRED_RECOVERY_GRACE == 40.0


def test_an_expired_turn_gets_at_most_the_recovery_grace() -> None:
    """A turn whose budget ran out may ask the record and the dialog once
    more — and the grace is all it gets.

    The page burns the whole window of both probes, so this is the worst case:
    the turn may not take longer than its budget plus the grace.
    """
    page = FakePage()
    page.reply_on_submit = False
    page.server_final_sleeps = True
    page.blocking_dialog_sleeps = True
    runner = _runner(
        page,
        expired_verdict_window=0.2,
        expired_dialog_window=0.1,
    )

    started = time.monotonic()
    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.2))
    elapsed = time.monotonic() - started

    assert caught.value.kind is ErrorKind.incomplete
    assert elapsed <= 0.2 + 0.3 + 0.5, "the turn took longer than its grace"


# ---------------------------------------------------------------------------
# The stale Stop button: a reload only after the server says so
# ---------------------------------------------------------------------------


def test_a_busy_page_is_not_reloaded_while_the_reply_may_still_run() -> None:
    """The composer is busy and the record does not show the turn as finished:
    the conversation is NOT reloaded, and the turn says so."""
    page = FakePage(convo="chat-1")
    page.state_hook = lambda: PageState(convo="chat-1", stop=True)
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        idle_wait=0.05,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert "NOT reloaded" in caught.value.message, caught.value.message
    assert page.in_place_opens == []
    assert page.opened == []
    assert page.inserts == 0
    assert page.prompts_sent == 0


def test_a_busy_page_is_reloaded_once_the_server_says_the_turn_is_over() -> None:
    """The record shows the turn as finished: the composer may be reset."""
    page = FakePage(convo="chat-1")
    page.in_place_open = True
    page.final_turn = ServerTurn(done=True, text="the earlier reply", finish="stop")

    def state() -> PageState:
        if page.in_place_opens:
            # The conversation was reopened: the page is idle again.
            return PageState(convo="chat-1")
        return PageState(convo="chat-1", stop=True)

    page.state_hook = state
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        idle_wait=0.05,
    )

    asyncio.run(runner.run("hello", budget=30.0))

    assert page.in_place_opens == ["chat-1"]
    assert page.prompts_sent == 1


# ---------------------------------------------------------------------------
# A composer that cannot be read
# ---------------------------------------------------------------------------


def test_a_composer_that_cannot_be_read_is_never_typed_into() -> None:
    """An unreadable page is not an idle page: nothing is typed, and nothing
    is sent."""
    page = FakePage()
    page.unreadable_state = True
    runner = _runner(page, idle_wait=0.05)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert "could not be read" in caught.value.message, caught.value.message
    assert page.inserts == 0
    assert page.presses == 0
    assert page.prompts_sent == 0


# ---------------------------------------------------------------------------
# The corpus, decided over the fake page
# ---------------------------------------------------------------------------


def test_case_1_2_a_drifted_tab_is_steered_back_before_the_send() -> None:
    """1.2 — the tab shows another chat: the turn steers back to the pinned
    one and sends there, not into the other chat."""
    page = FakePage(convo="chat-B")
    page.in_place_open = True
    conversation = Conversation(page)
    conversation.latch("chat-A")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.in_place_opens == ["chat-A"]
    assert page.opened == []
    # The prompt went into the pinned chat, not into the one the tab showed.
    assert page.convo == "chat-A"
    assert page.prompts_sent == 1


def test_case_1_4_a_deleted_conversation_is_an_error_and_not_a_new_chat() -> None:
    """1.4 — the conversation is gone server-side: the turn fails, and it does
    not start a new chat in its place."""
    page = FakePage(convo="")
    page.in_place_open = False
    page.navigation_lands_blank = True
    conversation = Conversation(page)
    conversation.latch("chat-A")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert "chat-A" in caught.value.message, caught.value.message
    # Only the pinned conversation was opened; no fresh chat was started.
    assert page.opened == ["https://chatgpt.com/c/chat-A"]
    assert page.new_chats == 0
    assert page.prompts_sent == 0


def test_case_2_1_a_tab_closed_mid_generation_is_reattached() -> None:
    """2.1 — the tab was closed while the assistant was generating: the pinned
    conversation is reopened, the turn keeps observing, and the reply comes
    back."""
    page = FakePage(convo="chat-1")
    page.in_place_open = True
    page.reply_on_submit = False
    page.detached_reads = 4

    def after_submit(reads: int) -> PageState:
        return PageState(convo="chat-1", user_count=1, assistant_count=1, atext="the reply")

    page.after_submit = after_submit
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.in_place_opens == ["chat-1"]
    # The prompt was sent once, and never sent again.
    assert page.prompts_sent == 1
    assert page.presses == 1


def test_case_2_2_a_lost_tab_without_an_id_says_there_is_nothing_to_reattach() -> None:
    """2.2 — there is no conversation id yet, so there is nothing to reattach
    to: the turn says so instead of guessing a conversation."""
    page = FakePage(convo="")
    page.reply_on_submit = False
    page.detached_reads = 5
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert "rerun" in caught.value.message, caught.value.message
    # The prompt was sent once, and never sent again.
    assert page.prompts_sent == 1
    assert page.presses == 1


def test_case_3_4_a_tab_that_dies_before_the_receipt_is_reattached() -> None:
    """3.4 — the tab died between the submit and the receipt: the turn
    reattaches to the pinned conversation and never sends the prompt again."""
    page = FakePage(convo="chat-1")
    page.in_place_open = True
    page.detached_user_reads = 1
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.in_place_opens == ["chat-1"]
    # The prompt was sent once, and never sent again.
    assert page.prompts_sent == 1
    assert page.presses == 1


def test_case_4_2_a_slow_react_clear_is_not_a_failed_submit() -> None:
    """4.2 — the page renders the new user turn slowly: the submit is not a
    failure, and the prompt is not sent a second time."""
    page = FakePage()
    page.visible_users = lambda reads: UserTurns(
        count=0 if reads < 3 else 1,
        ids=() if reads < 3 else ("u1",),
        texts=() if reads < 3 else ("hello",),
    )
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.prompts_sent == 1
    assert page.presses == 1
    # The ladder was not needed: no fallback, no second send.
    assert SEND_BUTTON_SELECTOR not in page.clicks
    assert page.dispatches == 0


def test_case_5_2_a_browser_closed_before_the_first_turn_opens_a_fresh_chat() -> None:
    """5.2 — another process closed the browser before turn one: a fresh chat
    is opened and the turn continues."""
    page = FakePage(convo="")
    page.detached_baseline = True
    runner = _runner(page)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.new_chats == 1
    assert page.prompts_sent == 1


def test_case_5_3_a_browser_closed_after_the_submit_is_reattached() -> None:
    """5.3 — another process closed the browser after the submit: the pinned
    conversation is reopened and the prompt is not sent again."""
    page = FakePage(convo="chat-1")
    page.in_place_open = False
    page.reply_on_submit = False
    page.detached_reads = 4

    def after_submit(reads: int) -> PageState:
        return PageState(convo="chat-1", user_count=1, assistant_count=1, atext="the reply")

    page.after_submit = after_submit
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    # The sidebar link was gone with the browser: the conversation was opened
    # by URL.
    assert page.opened == ["https://chatgpt.com/c/chat-1"]
    # The prompt was sent once, and never sent again.
    assert page.prompts_sent == 1
    assert page.presses == 1


# ---------------------------------------------------------------------------
# The recovery does not swallow a cancel or a timeout
# ---------------------------------------------------------------------------


def test_a_cancel_during_the_recovery_is_a_cancel_and_not_a_lost_tab() -> None:
    """The recovery is an operation of its own: a cancel that arrives while
    the tab is being reopened is the reason the recovery stopped.

    The detached-tab error it was recovering from must not be what the caller
    hears — and the prompt may still be on the server, so the submission
    stays unknown.
    """
    page = FakePage(convo="chat-1")
    page.detached_user_reads = 1
    page.open_error = AppError(ErrorKind.cancelled, "the run was cancelled")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled
    assert caught.value.submitted is Submitted.unknown
    # And the prompt was never sent again.
    assert page.prompts_sent == 1


def test_a_timeout_during_the_recovery_is_a_timeout_and_not_a_lost_tab() -> None:
    """The budget running out during the recovery is a timeout, not the
    detached-tab error the recovery was answering."""
    page = FakePage(convo="chat-1")
    page.detached_user_reads = 1
    page.open_error = AppError(ErrorKind.timeout, "chrome-use open timed out")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.timeout
    assert caught.value.submitted is Submitted.unknown
    assert "tab this command was driving is gone" not in caught.value.message


def test_a_cancel_during_the_server_verdict_is_not_an_incomplete_turn() -> None:
    """The recovery grace asks the conversation record once. A cancel during
    that read must not be reported as a turn that did not complete."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    page.server_final_error = AppError(ErrorKind.cancelled, "the run was cancelled")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        expired_verdict_window=0.2,
        expired_dialog_window=0.1,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.2))

    assert caught.value.kind is ErrorKind.cancelled
    reported = classify(caught.value, True)
    assert reported.submitted is Submitted.yes


def test_a_cancel_during_the_dialog_probe_is_not_an_incomplete_turn() -> None:
    """The same for the blocking-dialog probe: a cancel there is not a turn
    that did not complete, and not a blocked page."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    page.blocking_dialog_error = AppError(ErrorKind.cancelled, "the run was cancelled")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        expired_verdict_window=0.2,
        expired_dialog_window=0.1,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.2))

    assert caught.value.kind is ErrorKind.cancelled
    assert caught.value.kind is not ErrorKind.page_blocked


def test_a_broken_read_is_still_only_the_absence_of_a_verdict() -> None:
    """A record that cannot be read is best effort: there is no verdict, and
    the grace goes on to the dialog. Only a CANCEL is not that."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    page.server_final_error = AppError(ErrorKind.error, "the record could not be read")
    page.blocking_dialog_error = AppError(ErrorKind.error, "the page could not be read")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        expired_verdict_window=0.2,
        expired_dialog_window=0.1,
    )

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=0.2))

    assert caught.value.kind is ErrorKind.incomplete


# ---------------------------------------------------------------------------
# Browser/page recovery, corpus section 7 (#32)
# ---------------------------------------------------------------------------


def _limited(*, retry: bool = True) -> ChatLoading:
    """The chat-specific temporary load limit, as the page shows it."""
    return ChatLoading(
        loading=True,
        message="A temporary limit is preventing this chat from loading. Try again later.",
        retry=retry,
    )


def _ready_composer(page: FakePage) -> None:
    """The page stops showing the limit and offers its composer again."""
    page.limit = ChatLoading()
    page.composer_present = True


def test_case_7_1_the_load_limits_own_retry_is_pressed_once_and_the_chat_comes_back() -> None:
    """7.1 — the chat is refusing to load and its panel has a usable Retry:
    the Retry is pressed, once, and the same pinned conversation becomes
    ready. No fresh chat is opened."""
    page = FakePage(convo="chat-1")
    page.limit = _limited()
    page.composer_present = False
    page.retry_works = True
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        recovery_backoff=0.01,
        recovery_retry_settle=0.05,
        recovery_settle_poll=0.01,
    )

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.retries == 1, "the Retry is pressed exactly once"
    assert page.prompts_sent == 1
    # The pinned conversation is the one recovered, and no other chat is made.
    assert page.new_chats == 0
    assert page.in_place_opens == [] and page.opened == [], "no navigation was needed"
    assert conversation.convo_id == "chat-1"


def test_case_7_2_without_a_retry_the_page_reattaches_to_the_pinned_chat() -> None:
    """7.2 — the limit is there and there is no Retry to press: a bounded
    in-place reattach brings the same conversation back, once."""
    page = FakePage(convo="chat-1")
    page.limit = _limited(retry=False)
    page.composer_present = False
    page.in_place_open = True
    conversation = Conversation(page)
    conversation.latch("chat-1")

    def reattached() -> None:
        # Reattaching is what clears the limit here: the app's own sidebar
        # link re-renders the conversation.
        page.limit = ChatLoading()
        page.composer_present = True

    page.on_in_place_open = reattached
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        recovery_backoff=0.01,
        recovery_retry_settle=0.05,
        recovery_settle_poll=0.01,
    )

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.retries == 0, "there was no Retry to press"
    assert page.in_place_opens == ["chat-1"], "the pinned chat, through the sidebar"
    assert page.new_chats == 0, "never a fresh chat"
    assert page.prompts_sent == 1


def test_case_7_3_a_limit_that_survives_the_retry_navigates_once_back_to_the_pinned_chat() -> None:
    """7.3 — the retry did not clear the limit: the recovery falls back to one
    navigation back to the pinned conversation, never to a fresh chat."""
    page = FakePage(convo="chat-1")
    page.limit = _limited()
    page.composer_present = False
    page.retry_works = False
    conversation = Conversation(page)
    conversation.latch("chat-1")
    opened: list[str] = []

    async def still_limited_after_open(url: str, timeout: float, **_: object) -> None:
        opened.append(url)

    page.open = still_limited_after_open
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        recovery_backoff=0.01,
        recovery_retry_settle=0.05,
        recovery_settle_poll=0.01,
    )

    # The budget is small on purpose: the reattach waits for a composer that
    # never comes, and the point of the test is that the wait is bounded by the
    # turn rather than by a fresh budget of its own.
    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=3.0))

    assert page.new_chats == 0, "a fresh chat is never the fallback"
    assert page.retries == 1, "the Retry is pressed once, never again"
    # THE assertion this case is named for: exactly one full navigation, and
    # never a second attempt at the same URL.
    assert len(opened) == 1, f"navigated {len(opened)} times: {opened}"
    assert opened == ["https://chatgpt.com/c/chat-1"], "the pinned conversation"
    assert page.prompts_sent == 0
    assert caught.value.kind is ErrorKind.page_blocked, caught.value.message
    assert "not sent" in caught.value.message


def test_case_7_4_the_account_throttle_is_not_a_chat_loading_limit() -> None:
    """7.4 — an account-wide "Too many requests" is a cooldown, and it is not
    retried as if one chat were refusing to load."""
    page = FakePage(convo="chat-1")
    page.limit = ChatLoading()  # not the chat-specific limit
    page.composer_present = False
    page.rate_limited = True
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.rate_limited
    assert page.retries == 0, "the throttle is never retried"
    assert page.new_chats == 0


def test_case_7_5_a_finished_turn_behind_a_stale_tab_is_recovered_from_the_record() -> None:
    """7.5 — the record says the turn is over while the tab still shows the
    generation: the reply comes from the record, instead of the turn timing
    out on a stale page — and the stale tab is not reloaded to get it."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = True
    # The page keeps claiming it is generating, forever.
    page.after_submit = lambda _reads: PageState(convo="chat-1", user_count=1, stop=True)
    page.final_turn = ServerTurn(done=True, text="the record's reply", finish="stop")
    page.in_place_open = True
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        recovery_backoff=0.01,
    )

    reply = asyncio.run(runner.run("hello", budget=5.0))

    assert reply == "the record's reply"
    assert page.prompts_sent == 1
    # The record is authoritative; the tab is a keyboard, and reloading it
    # while the reply could be running is what 7.6 forbids.
    assert page.in_place_opens == []


def test_case_7_6_an_open_turn_behind_a_quiet_dom_keeps_observing() -> None:
    """7.6 — the record says the turn is still open: the turn keeps observing
    with a heartbeat, and the quiet DOM is not read as a hang."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = True
    generating_until = [0.0]

    def after_submit(_reads: int) -> PageState:
        if generating_until[0] == 0.0:
            generating_until[0] = time.monotonic() + 0.25
        if time.monotonic() < generating_until[0]:
            return PageState(convo="chat-1", user_count=1, stop=True)
        return PageState(convo="chat-1", user_count=1, assistant_count=1, atext=page.reply)

    page.after_submit = after_submit
    # The record says the turn is open for the whole wait.
    page.final_turn = ServerTurn(done=False, text="")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        recovery_backoff=0.01,
    )

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    # An open turn is never "stale": the tab is left alone.
    assert page.in_place_opens == []
    assert page.opened == []


def test_case_7_7_a_recovered_turn_never_resubmits_the_prompt() -> None:
    """7.7 — the turn was submitted, and the tab went away: the recovery
    reconnects and observes. The prompt is not typed or sent again."""
    page = FakePage(convo="chat-1")
    page.in_place_open = True
    page.reply_on_submit = False
    page.detached_reads = 4
    page.after_submit = lambda _reads: PageState(
        convo="chat-1", user_count=1, assistant_count=1, atext="the reply"
    )
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.prompts_sent == 1, "submitted once"
    assert page.inserts == 1, "typed once: the recovery does not refill the composer"
    assert page.presses == 1, "pressed once: the recovery does not resubmit"


# ---------------------------------------------------------------------------
# Cancellation during recovery (review of #46)
# ---------------------------------------------------------------------------
#
# A cancel is the user's decision. Reporting it as "the page would not load"
# tells them something false about their own browser, so each of these checks
# the OUTCOME through the turn, not only the recovery's return value.


def _cancel_during(*, after: float = 0.02):
    """A cancel flag, and a task that flips it once the turn is under way."""

    async def arm(flag: list[bool]) -> None:
        await asyncio.sleep(after)
        flag[0] = True

    return [False], arm


def _limited_runner(page: FakePage, flag: list[bool]) -> TurnRunner:
    conversation = Conversation(page)
    conversation.latch("chat-1")
    return TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: flag[0],
        recovery_backoff=0.01,
        recovery_retry_settle=0.3,
        recovery_settle_poll=0.02,
    )


def test_a_cancel_while_waiting_for_the_retry_is_cancelled_not_page_blocked() -> None:
    """The Retry was pressed and the recovery is waiting for the limit to
    clear when the user cancels. The turn must say `cancelled`."""
    page = FakePage(convo="chat-1")
    page.limit = _limited()
    page.composer_present = False
    page.retry_works = False  # the panel never clears
    page.in_place_open = False
    flag, arm = _cancel_during()
    runner = _limited_runner(page, flag)

    async def body() -> None:
        task = asyncio.create_task(arm(flag))
        try:
            await runner.run("hello", budget=30.0)
            pytest.fail("the turn should have been cancelled")
        finally:
            await task

    with pytest.raises(AppError) as caught:
        asyncio.run(body())

    assert caught.value.kind is ErrorKind.cancelled, caught.value.message
    assert caught.value.submitted is Submitted.no
    assert page.prompts_sent == 0, "the prompt was never sent"


def test_a_cancel_during_the_reattach_backoff_is_cancelled() -> None:
    """The cancel lands while the recovery waits before reattaching."""
    page = FakePage(convo="chat-1")
    page.limit = _limited(retry=False)  # no Retry: straight to the backoff
    page.composer_present = False
    page.in_place_open = False
    flag, arm = _cancel_during()
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(
        page,
        conversation,
        poll_interval=0.01,
        cancelled=lambda: flag[0],
        # A backoff long enough that the cancel lands inside it.
        recovery_backoff=0.5,
    )

    async def body() -> None:
        task = asyncio.create_task(arm(flag))
        try:
            await runner.run("hello", budget=30.0)
            pytest.fail("the turn should have been cancelled")
        finally:
            await task

    with pytest.raises(AppError) as caught:
        asyncio.run(body())

    assert caught.value.kind is ErrorKind.cancelled
    assert caught.value.submitted is Submitted.no


def test_a_cancel_during_a_page_probe_is_cancelled() -> None:
    """The cancel lands while the recovery is reading the page, and the probe
    itself reports it. That is still the user's cancel, not a page failure."""
    page = FakePage(convo="chat-1")
    page.limit = _limited(retry=False)
    page.composer_present = False
    page.in_place_open = False
    state_calls = [0]
    original = page.state

    async def cancelling_state(timeout: float):
        state_calls[0] += 1
        if state_calls[0] > 2:
            raise AppError(ErrorKind.cancelled, "the run was cancelled")
        return await original(timeout)

    page.state = cancelling_state
    runner = _limited_runner(page, [False])

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled, caught.value.message
    assert caught.value.submitted is Submitted.no
    assert page.prompts_sent == 0


def test_a_cancel_during_the_reattach_after_the_submit_says_the_prompt_was_sent() -> None:
    """The prompt was sent, and the cancel lands while the turn is recovering
    the page. The error must not claim the prompt was never sent: that is what
    would let a caller send it a second time."""
    page = FakePage(convo="chat-1")
    page.reply_on_submit = False
    page.detached_reads = 4  # the tab is gone, so the turn reattaches
    page.open_error = AppError(ErrorKind.cancelled, "the run was cancelled")
    conversation = Conversation(page)
    conversation.latch("chat-1")
    runner = TurnRunner(page, conversation, poll_interval=0.01)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.kind is ErrorKind.cancelled, caught.value.message
    assert caught.value.submitted is Submitted.yes
    assert page.prompts_sent == 1, "the prompt was sent exactly once"


class _CountingRecovery:
    """A recovery that only records what it was asked to do."""

    def __init__(self) -> None:
        self.observes = 0
        self.firsts: list[PageView | None] = []

    async def observe(self, deadline: Deadline) -> PageView:
        self.observes += 1
        return PageView(
            observation=Observation.chat_loading,
            loading=ChatLoading(loading=True, message="A temporary limit", retry=False),
        )

    async def ensure_ready(
        self, deadline: Deadline, *, first: PageView | None = None
    ) -> Observation:
        self.firsts.append(first)
        return Observation.chat_loading


def test_the_reattach_hands_over_the_reading_it_already_took() -> None:
    """One read, one decision.

    Every probe is a `chrome-use` process against a surface that throttles on
    requests, so a caller that just observed the page must not make it observe
    again for the same decision: the reading it took is handed to the
    recovery instead.
    """
    page = FakePage()
    runner = _runner(page)
    recovery = _CountingRecovery()
    runner.recovery = recovery  # ty: ignore[invalid-assignment]

    asyncio.run(runner._reattach(Deadline.in_seconds(10.0)))

    assert recovery.observes == 1, "the page was observed once"
    assert len(recovery.firsts) == 1
    assert recovery.firsts[0] is not None, "the reading was handed over"


# Review round five: a cancel must not be swallowed before anything is sent
# ---------------------------------------------------------------------------


def test_a_cancel_while_reading_the_rejection_stops_before_enter() -> None:
    """A run the user stopped must not go on to send the prompt.

    `_rejection_text` is read before Enter, so swallowing a cancellation there
    would press Enter on a turn that was already cancelled.
    """
    page = FakePage()
    page.rejection_error = AppError(ErrorKind.cancelled, "the run was cancelled")
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=5))

    assert caught.value.kind is ErrorKind.cancelled
    assert page.presses == 0, "Enter must not be pressed after a cancellation"


def test_a_cancel_during_the_submit_ladder_stops_the_fallbacks() -> None:
    """The same policy inside the ladder: no further send attempts."""
    page = FakePage()
    page.press_raises = None
    page.swallow_enter = True  # no user turn appears, so the ladder runs
    # The first read (before Enter) succeeds, the ladder's read is cancelled.
    reads = {"count": 0}

    async def rejection(timeout: float) -> RejectionReading:
        reads["count"] += 1
        if reads["count"] > 1:
            raise AppError(ErrorKind.cancelled, "cancelled while submitting")
        return RejectionReading()

    page.rejection = rejection
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=5))

    assert caught.value.kind is ErrorKind.cancelled
    # The composer click belongs to typing; the ladder's fallback is the send
    # button, and it must not be pressed after a cancellation.
    assert SEND_BUTTON_SELECTOR not in page.clicks, "no send-button fallback"
    assert page.dispatches == 0, "no synthetic Enter after a cancellation"


# ---------------------------------------------------------------------------
# A refusal that reuses the notice it already had
# ---------------------------------------------------------------------------

_TOO_LONG = "The message you submitted was too long, please edit it and resubmit"


def test_a_notice_filled_again_is_a_refusal_and_not_a_lost_submit() -> None:
    """The same node, the same wording: only the write tells it apart.

    The phrase is on the page exactly as often as before the attempt, so
    without the write the refusal looks like the stale notice that never went
    away — and the turn reports a lost submit instead of a refusal, which
    ends the reduction schedule after one try.
    """
    page = FakePage()
    page.swallow_enter = True  # no user turn appears, so the ladder runs
    page.rejection_text = _TOO_LONG
    page.rejection_counts = {_TOO_LONG: 1}
    reads = {"count": 0}

    def rewrites() -> dict[str, int]:
        # The reading before Enter sees no write; the ladder's read sees one.
        reads["count"] += 1
        return {} if reads["count"] == 1 else {_TOO_LONG: 1}

    page.rejection_rewrites = rewrites
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=5))

    assert caught.value.kind is ErrorKind.not_submitted
    assert "too long" in caught.value.message


# ---------------------------------------------------------------------------
# Review round six: an upload never clears somebody else's attachments
# ---------------------------------------------------------------------------


def test_an_upload_refuses_a_composer_that_already_holds_attachments() -> None:
    """The tiles may be the user's, and this tool cannot tell them apart.

    The old code clicked whatever it guessed were remove buttons, which
    silently deleted hand-attached files before sending (PR #48 review,
    round six).
    """
    page = FakePage()
    page.upload_tiles = 1  # the composer already holds something
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=5, images=["shot.png"]))

    assert caught.value.kind is ErrorKind.error
    assert "already holds attachments" in caught.value.message
    assert page.presses == 0, "nothing is sent"
    assert page.uploaded == [], "and nothing is uploaded over it"
    assert page.tagged == [], "the composer is not even touched"


def test_an_upload_on_an_empty_composer_works() -> None:
    page = FakePage()
    page.upload_tiles = 0
    runner = _runner(page)

    runner_pages = asyncio.run(runner.run("hello", budget=5, images=["a.png", "b.png"]))
    assert runner_pages == "the reply"
    assert page.uploaded == ["a.png", "b.png"]
    assert page.tagged != [], "the input is stamped before the upload"
    assert page.presses == 1, "and the message is sent exactly once"


def test_a_refused_upload_leaves_the_composer_untouched_for_the_next_run() -> None:
    """A failed run must not leave a state the next run clears."""
    page = FakePage()
    page.upload_tiles = 2
    runner = _runner(page)

    with pytest.raises(AppError):
        asyncio.run(runner.run("hello", budget=5, images=["a.png"]))

    assert page.upload_tiles == 2, "the page still holds what it held"
    assert page.uploaded == []


def test_an_upload_that_fails_never_sends() -> None:
    page = FakePage()
    page.upload_tiles = 0
    page.upload_error = AppError(ErrorKind.error, "the upload failed")
    runner = _runner(page)

    with pytest.raises(AppError):
        asyncio.run(runner.run("hello", budget=5, images=["a.png"]))
    assert page.presses == 0, "a failed upload is not a message to send"


# ---------------------------------------------------------------------------
# Review round seven: a cancellation never continues the submit ladder
# ---------------------------------------------------------------------------


def test_a_cancel_during_the_send_click_stops_the_ladder() -> None:
    """`_ignore` swallowed every `AppError`, including a cancellation.

    The send-button click runs after Enter, so continuing the ladder could
    send the prompt a second time for a run the user had already stopped.
    """
    page = FakePage()
    page.swallow_enter = True  # no user turn, so the ladder runs
    page.click_cancels = SEND_BUTTON_SELECTOR
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=5))

    assert caught.value.kind is ErrorKind.cancelled
    assert page.dispatches == 0, "no synthetic Enter after a cancellation"


def test_a_cancel_while_waiting_for_the_user_turn_is_cancelled_not_ambiguous() -> None:
    """The wait after Enter turns a page error into `ambiguous`.

    A cancellation is not that: the user asked to stop, and reporting
    `unknown` would invite the caller to retry the prompt they stopped.
    """
    page = FakePage()
    page.swallow_enter = True
    page.user_turns_error = AppError(ErrorKind.cancelled, "cancelled while waiting")
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=5))

    assert caught.value.kind is ErrorKind.cancelled
    assert caught.value.kind is not ErrorKind.submit_unknown
    assert page.dispatches == 0


def test_a_cancel_between_the_second_and_third_rung_stops_the_ladder() -> None:
    """The fallback Enter is the last rung, and a stop ends the ladder.

    The send-button rung is inert here (the fake swallows it too), so the
    synthetic Enter is the rung that gets cancelled — and nothing follows it.
    """
    page = FakePage()
    page.swallow_enter = True
    page.inert_send_button = True
    page.dispatch_cancels = True
    runner = _runner(page)

    # The three wait windows are 3s, 5s and 5s: the budget has to outlast the
    # first two for the third rung to be reached at all.
    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30))

    assert caught.value.kind is ErrorKind.cancelled
    assert page.dispatches == 1, "the rung that cancelled ran once, and no more followed"


def test_a_cancellation_after_enter_is_never_reported_as_not_submitted() -> None:
    """The prompt may be on the server, so the report cannot say "not sent"."""
    page = FakePage()
    page.swallow_enter = True
    page.click_cancels = SEND_BUTTON_SELECTOR
    runner = _runner(page)

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=5))

    assert caught.value.submitted is not Submitted.no


def test_the_connector_flow_mentions_the_app_before_the_message() -> None:
    """`ask --connector` mentions the app first, and only then the message."""
    page = FakePage()
    runner = _runner(page, connector="chatgpt-use")

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert page.typed == ["@chatgpt-use"], "the mention is typed, not the message"
    assert page.user_texts == ["hello"]
    assert page.prompts_sent == 1, "the mention's Enter did not send a prompt"


def test_a_connector_that_leaves_no_pill_fails_the_turn() -> None:
    """The app was chosen, but no pill appeared: the turn fails unsent."""
    page = FakePage()
    page.pill_present = False
    runner = _runner(page, connector="chatgpt-use")

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert "no pill" in str(caught.value)
    assert page.prompts_sent == 0, "nothing was sent"
