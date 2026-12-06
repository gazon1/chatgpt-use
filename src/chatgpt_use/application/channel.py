"""The channel: the one door between a command and the ChatGPT window.

The channel is where the pieces meet, and it is deliberately thin. It owns
exactly three things:

- **the lock.** The shared ChatGPT surface is concurrency-1: one logged-in
  tab and an account that rate-limits hard. The lock is taken before the
  browser is touched and released when the channel closes — never per turn.
- **the classification.** A failure says whether the prompt reached ChatGPT,
  and that answer comes from the turn's own evidence, not from the shape of
  the exception. A turn that failed before the submit is "not submitted" and
  safe to retry; a turn that failed after it is "incomplete".
- **the refusal.** A too-long rejection is neither of those: ChatGPT refused
  the message, so it reached no conversation. It is raised as it is, because
  the ask use case is the one place allowed to react to it (issue #33).

Everything else — which browser, which profile, which conversation — is
behind the ports below. The concrete parts live in the adapters and are
wired in the composition root, so this module stays free of Chrome, of
`chrome-use` and of the DOM.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any, Protocol

from ..domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from ..domain.models import CommandOutcome, ErrorInfo
from ..domain.reduction import PromptRejectedTooLong
from ..domain.turn import Deadline, RefreshOutcome, classify

__all__ = ["Channel", "PacingPort", "Session", "SessionOpener", "SurfacePort", "TurnPort"]


class PacingPort(Protocol):
    """The account's cooldown, shared by every process on this machine.

    chatgpt.com throttles the ACCOUNT by request count, and the dialog going
    away does not mean the cooldown has. A run that opens the page anyway
    (about 45 requests) pushes the account further into the throttle, so the
    check happens before the browser is touched.
    """

    def refuse_message(self) -> str | None:
        """The refusal a run in cooldown gets, or `None` to go ahead."""
        ...

    def page_load(self) -> None:
        """Record that this run loaded a page, and warn when pacing is hot."""
        ...

    def sent(self) -> None:
        """Record that this run submitted a prompt."""
        ...

    def rate_limited(self) -> None:
        """Record a throttle hit, which starts or extends the cooldown."""
        ...


class SurfacePort(Protocol):
    """The lock on the shared ChatGPT surface."""

    async def __aenter__(self) -> SurfacePort: ...

    async def __aexit__(self, *_exc: object) -> None: ...


class TurnPort(Protocol):
    """One turn: submit, observe, complete."""

    @property
    def submitted(self) -> bool:
        """Whether the prompt reached ChatGPT.

        Set the moment the submit is accepted; every later failure is
        "incomplete", never "not sent".
        """
        ...

    @property
    def conversation_id(self) -> str | None:
        """The conversation this turn landed in, once ChatGPT has an id for it."""
        ...

    async def run(self, message: str, *, budget: float, images: Sequence[str] = ()) -> str:
        """Send `message` and return the reply."""
        ...


class Session(Protocol):
    """A live ChatGPT window: a turn to run, and the refresh side flow."""

    @property
    def turn(self) -> TurnPort: ...

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        """Wait for the reply a conversation already holds, without typing."""
        ...

    async def stop(self, conversation_id: str, *, budget: float) -> None:
        """Press stop on one pinned conversation, and nothing else."""
        ...

    async def refresh(self, connector: str, url: str, *, timeout: float) -> RefreshOutcome:
        """Re-sync a connector in the ChatGPT settings page."""
        ...

    async def set_title(self, title: str, *, timeout: float) -> bool:
        """Set the visible title of the conversation, through the page's own UI.

        False when the title could not be set or could not be read back: a
        rename that cannot be seen is not a rename.
        """
        ...


class SessionOpener(Protocol):
    """What opens a session."""

    async def open(self) -> Session:
        """Open ChatGPT and return the session."""
        ...


def _left(deadline: Deadline | None, what: str) -> float | None:
    """What is left of the request's budget, or `None` for "the whole timeout"."""
    return None if deadline is None else deadline.remaining(what)


class Channel:
    """The ChatGPT surface, as the commands see it."""

    def __init__(
        self,
        *,
        surface: SurfacePort,
        opener: SessionOpener,
        timeout: float,
        pacing: PacingPort | None = None,
    ) -> None:
        self.surface = surface
        self.opener = opener
        self.timeout = timeout
        self.pacing = pacing
        #: The turn of the last `send`, so its conversation can be recorded.
        self.last_turn: TurnPort | None = None

    def hold(self) -> AbstractAsyncContextManager[Session]:
        """Hold the surface and one session for a whole multi-turn workflow.

        `run`, `review` and `work` are conversations: every step is a turn in
        the SAME chat, because that is where the model accumulates context.
        Opening per step would restart the conversation, and every open costs
        the account a page load. The lock is held across all of it for the same
        reason `send` holds it: the tab is shared.

        The cooldown is checked here, like every other door to the browser, and
        the page load is counted inside the lock.
        """
        return _Hold(self)

    async def send(
        self, message: str, *, images: Sequence[str] = (), budget: float | None = None
    ) -> str:
        """Send one message and return ChatGPT's completed reply.

        The lock is held for the whole logical request, the connection
        included, since opening the shared tab is itself destructive to
        whatever else is in it.

        `budget` is what the caller has left; without one the whole
        `--timeout` is spent, which is the Rust reference's behaviour for a
        single-turn command.
        """
        # The cheap refusal first, so a run in cooldown never even queues.
        self._refuse_if_cooling()
        async with self.surface:
            # `_open_session` reads the cooldown again, inside the lock: the
            # run we waited for is the one that may have recorded it.
            await self._open()
            return await self._attempt(message, images=images, budget=budget)

    async def send_attempts(
        self,
        messages: AsyncIterator[str],
        *,
        deadline: Deadline | None = None,
        images: Sequence[str] = (),
    ) -> str:
        """Send a sequence of attempts as ONE logical request.

        The oversized-prompt recovery (#33) resends the same request with less
        context, and it must do so without letting another run into the shared
        tab between the rejection and the retry: the tab is showing the
        conversation the rejected prompt was typed into, and another turn would
        move it. So the lock is taken once, the session is opened once, and
        every attempt is a turn in it (PR #48 review, finding 4).

        `messages` is an async iterator of attempt payloads: the caller decides
        what each attempt is by what it yields, this decides only that they
        share one hold.

        `deadline` is the one budget of the whole request, uploads, submits,
        observations and retries alike. Each attempt gets what is left of it,
        and no attempt starts once it is spent — otherwise five retries would
        mean five timeouts (PR #48 review, finding 2).
        """
        self._refuse_if_cooling()
        async with self.surface:
            # The re-check inside the lock belongs to `_open_session`, so every
            # door to the browser has it rather than just this one.
            await self._open()
            attempt = await anext(messages)
            while True:
                try:
                    return await self._attempt(
                        attempt, images=images, budget=_left(deadline, "sending the message")
                    )
                except PromptRejectedTooLong:
                    # The retry policy owns what happens next; this only keeps
                    # the tab and the lock for it. A spent budget is not a
                    # reason to spend another: it is the turn's own timeout.
                    if deadline is not None and deadline.expired():
                        raise AppError(
                            ErrorKind.timeout,
                            "the turn's budget is spent; the message was rejected as too long "
                            "and there is no time left to retry with less context",
                            submitted=Submitted.no,
                        ) from None
                    attempt = await anext(messages)

    async def _open(self) -> None:
        """Open the session for this logical request, once."""
        self.last_turn = (await self._open_session()).turn

    async def _open_session(self, *, honour_cooldown: bool = True) -> Session:
        """Open the browser — the one place that does.

        Every command that touches the browser comes through here, so the
        account policy cannot be satisfied for `ask` and quietly bypassed by
        `resume` or `refresh` (PR #48 review, finding 1):

        - the cooldown is read here, which is inside the surface lock, so the
          run we just waited for cannot have tripped it unseen;
        - the page load is counted, because pacing is about the requests the
          account actually sees, not about one command.

        `honour_cooldown=False` is for `cancel` alone: stopping a generation
        that is already running ends traffic rather than adding it, and
        refusing it would leave the account generating with nobody able to
        stop it. It still counts the page load.
        """
        if honour_cooldown:
            self._refuse_if_cooling()
        if self.pacing is not None:
            self.pacing.page_load()
        return await self.opener.open()

    async def _attempt(self, message: str, *, images: Sequence[str], budget: float | None) -> str:
        """One turn in the session this logical request already holds."""
        turn = self.last_turn
        if turn is None:
            raise AppError(ErrorKind.error, "the channel has no open session")
        try:
            reply = await turn.run(
                message, budget=self.timeout if budget is None else budget, images=images
            )
        except PromptRejectedTooLong:
            # ChatGPT refused the message: it reached no conversation, and
            # "not submitted" would be a lie the retry policy cannot tell apart
            # from a prompt that was sent (issue #33).
            raise
        except AppError as exc:
            self._note_if_throttled(exc)
            raise classify(exc, turn.submitted) from None
        except Exception as exc:
            raise classify(exc, turn.submitted) from None
        if self.pacing is not None:
            self.pacing.sent()
        return reply

    def _in_cooldown(self) -> str | None:
        return None if self.pacing is None else self.pacing.refuse_message()

    def _refuse_if_cooling(self) -> None:
        """Stop before the browser if the account is cooling down.

        Called twice with intent: once before waiting for the surface (a cheap
        refusal that touches nothing) and once after taking it, because the
        run that held the surface before this one is exactly the run that may
        have recorded the cooldown (PR #48 review, finding 1).
        """
        refusal = self._in_cooldown()
        if refusal is not None:
            raise AppError(ErrorKind.rate_limited, refusal, submitted=Submitted.no)

    def _note_if_throttled(self, exc: AppError) -> None:
        """A throttle hit extends the cooldown every later run reads."""
        if self.pacing is not None and exc.kind is ErrorKind.rate_limited:
            self.pacing.rate_limited()

    async def cancel_pinned(self, conversation_id: str, *, budget: float) -> CommandOutcome:
        """Stop the reply of `conversation_id`, and report how that ended.

        The lock is held like any other turn, and the tab is left open. A stop
        that the record confirms is `cancelled`; one it does not is
        `cancel_requested` — the reply may still be generating, and claiming
        otherwise would be a guess.
        """
        async with self.surface:
            # A stop is a safety operation: it ends traffic instead of adding
            # it, so a cooldown must not be able to leave a generation running
            # with nobody allowed to stop it. The page load is still counted.
            session = await self._open_session(honour_cooldown=False)
            try:
                await session.stop(conversation_id, budget=budget)
            except AppError as exc:
                if exc.kind is ErrorKind.cancelled:
                    return CommandOutcome(
                        status=RequestStatus.cancelled,
                        error=ErrorInfo(
                            kind=exc.kind, message=exc.message, submitted=Submitted.yes
                        ),
                    )
                if exc.kind is ErrorKind.cancel_requested:
                    return CommandOutcome(
                        status=RequestStatus.cancel_requested,
                        error=ErrorInfo(
                            kind=exc.kind, message=exc.message, submitted=Submitted.yes
                        ),
                    )
                raise
        return CommandOutcome(status=RequestStatus.already_finished, extra={"outcome": "completed"})

    async def await_reply(self, conversation_id: str, *, budget: float) -> str:
        """Wait for `conversation_id`'s reply in the server record.

        Nothing is typed and no page is driven beyond the signed-in origin the
        conversation API needs, so a resumed request cannot disturb anybody
        else's turn.
        """
        async with self.surface:
            session = await self._open_session()
            try:
                return await session.await_reply(conversation_id, budget=budget)
            except AppError as exc:
                raise classify(exc, True) from None

    async def refresh(self, connector: str, url: str) -> RefreshOutcome:
        """Re-sync a connector in the ChatGPT settings page.

        The tab is deliberately left open: closing it costs about 45 backend
        requests per run and trips the account's throttle.
        """
        async with self.surface:
            session = await self._open_session()
            return await session.refresh(connector, url, timeout=self.timeout)

    @property
    def conversation_id(self) -> str | None:
        return None if self.last_turn is None else self.last_turn.conversation_id


class _Hold:
    """One hold on the surface and one open session, yielded to a workflow."""

    def __init__(self, channel: Channel) -> None:
        self._channel = channel
        self._surface: Any = None

    async def __aenter__(self) -> Session:
        channel = self._channel
        channel._refuse_if_cooling()
        self._surface = channel.surface
        await self._surface.__aenter__()
        try:
            session = await channel._open_session()
        except BaseException:
            await self._surface.__aexit__(None, None, None)
            raise
        channel.last_turn = session.turn
        return session

    async def __aexit__(self, *_exc: object) -> None:
        await self._surface.__aexit__(None, None, None)
