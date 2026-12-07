"""`ask`: the message it sends, the ports it needs, and the envelope it returns.

Issue #16. One turn, one envelope, and no printing: the CLI prints, this
decides.

Issue #33 lives in `ask` and nowhere else. The message is built as typed
segments (`domain.reduction`), and a retry with less **context** happens on
exactly one condition: the page showed ChatGPT's own too-long rejection for
*this* attempt. Every other outcome — a timeout, a cancellation, a transport
that died, an ambiguous submit, a schema violation — ends the request, because
none of them says the message was refused for its size.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from ..domain.lifecycle import quoted
from ..domain.models import CommandOutcome, ErrorInfo, ReceiptWriteError
from ..domain.reduction import (
    REDUCTION_SCHEDULE,
    Message,
    Segment,
    SegmentKind,
    reduce_message,
)
from ..domain.structured import Schema, extract_value, instruction
from ..domain.turn import Deadline

__all__ = [
    "MAX_IMAGES",
    "AskInput",
    "ContextFile",
    "PromptPort",
    "ReceiptPort",
    "check_images",
    "envelope_for",
    "execute",
    "plain_envelope",
    "read_context",
    "send_with_reduction",
]

#: At most this many images per message.
MAX_IMAGES = 10

#: The image extensions the ChatGPT composer accepts.
IMAGE_KINDS = ("png", "jpg", "jpeg", "gif", "webp")


@dataclass(frozen=True, slots=True)
class ContextFile:
    """One `--file`, already read: the path is what a reader recognises."""

    path: str
    text: str


@dataclass(frozen=True, slots=True)
class AskInput:
    """One ask, as every front end describes it.

    `context` is text already in hand (the CLI's stdin, an MCP argument). The
    files are read by `read_context` before this is built, so a path that does
    not read costs no turn.
    """

    prompt: str
    files: tuple[ContextFile, ...] = ()
    images: tuple[str, ...] = ()
    context: str | None = None
    schema: Schema | None = None
    request_id: str | None = None


class PromptPort(Protocol):
    """The page, as `ask` needs it.

    One operation, not two: a request is sent by handing the port the whole
    sequence of attempts, because only the port can hold the shared tab across
    them. A port that offered only "send one attempt" could not, and the
    concurrency invariant would silently depend on which adapter was wired
    (PR #48 review, finding 2).
    """

    async def send_attempts(
        self,
        messages: AsyncIterator[str],
        *,
        deadline: Deadline | None = None,
        images: Sequence[str] = (),
    ) -> str:
        """Send the attempts of one logical request, under one hold on the tab.

        The port reads attempts from `messages` until one is accepted. It must
        ask for the next attempt only after `PromptRejectedTooLong`, which is
        the sole permission to resend, and it must keep the shared surface for
        the whole sequence: between the refusal and the retry the tab is still
        showing the conversation the rejected prompt was typed into.

        Raises `PromptRejectedTooLong` only if the attempts run out; any other
        failure ends the request and is never a reason to resend.
        """
        ...

    @property
    def conversation_id(self) -> str | None:
        """The chat the last send landed in, once ChatGPT has one."""
        ...

    @property
    def timeout(self) -> float:
        """The wall-clock budget one turn of this caller gets."""
        ...


class ReceiptPort(Protocol):
    """The receipts, as `ask` needs them."""

    def claim(self, request_id: str) -> bool: ...

    def note_attempt(self, request_id: str, attempts: int, omitted: int) -> object: ...

    def finish(
        self,
        request_id: str,
        *,
        status: str,
        submitted: Submitted | None,
        error: ErrorInfo | None,
        conversation_id: str | None,
    ) -> object: ...


@dataclass(frozen=True, slots=True)
class Ports:
    """Everything one `ask` reaches outside itself."""

    prompt: PromptPort
    receipts: ReceiptPort | None = None
    say: Callable[[str], None] = field(default=lambda _line: None)


def _diagnostic(ports: Ports, line: str) -> None:
    """Say a diagnostic line, best effort.

    A diagnostic is not part of the answer: a stderr that fails -- a
    closed pipe, a broken terminal -- must not take the reply of the turn
    with it, and it must not swallow what really happened. The outcome is
    built from the turn, not from the diagnostics (review, round
    thirteen).
    """
    with suppress(Exception):
        ports.say(line)


# ---------------------------------------------------------------------------
# The input
# ---------------------------------------------------------------------------


def check_images(paths: Sequence[str]) -> tuple[str, ...]:
    """The image paths, canonical and plain, or a typed refusal.

    Checked before anything is sent: a path that is not an image the composer
    accepts must not cost a turn, and must never be uploaded silently as
    something else.
    """
    if len(paths) > MAX_IMAGES:
        raise AppError(
            ErrorKind.error,
            f"at most {MAX_IMAGES} images per message, got {len(paths)}",
            submitted=Submitted.no,
        )
    checked: list[str] = []
    for path in paths:
        kind = Path(path).suffix.lower().lstrip(".")
        if kind not in IMAGE_KINDS:
            raise AppError(
                ErrorKind.error,
                f"not a supported image ({', '.join(IMAGE_KINDS)}): {path}",
                submitted=Submitted.no,
            )
        try:
            full = Path(path).resolve(strict=True)
        except OSError as exc:
            raise AppError(
                ErrorKind.error, f"image not found: {path} ({exc})", submitted=Submitted.no
            ) from None
        if not full.is_file():
            raise AppError(ErrorKind.error, f"image is not a file: {path}", submitted=Submitted.no)
        checked.append(_plain_path(str(full)))
    return tuple(checked)


def _plain_path(path: str) -> str:
    r"""`resolve` yields a verbatim path on Windows (`\\?\C:\x`); chrome-use wants
    the plain form (`C:\x`, `\\server\share\x`). Other paths pass through."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[len("\\\\?\\UNC\\") :]
    return path[len("\\\\?\\") :] if path.startswith("\\\\?\\") else path


def read_context(files: Sequence[str]) -> tuple[ContextFile, ...]:
    """The `--file` contents, or a typed refusal naming the file."""
    read: list[ContextFile] = []
    for path in files:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AppError(
                ErrorKind.error,
                f"failed to read context file: {path} ({exc})",
                submitted=Submitted.no,
            ) from None
        read.append(ContextFile(path=path, text=text))
    return tuple(read)


def message_for(input: AskInput) -> Message:
    """The ask as typed segments: the files, then stdin, then the prompt.

    The rendering is the Rust `compose`'s, character for character, so the
    first attempt is the message it always was. What is new is that the parts
    say what they are: the prompt (and the `--output-schema` instruction that
    belongs with it) is `required` and is never touched, and the context
    carries its source and a priority — a later `--file` is more specific, so
    the reducer keeps it longest.
    """
    segments: list[Segment] = []
    for index, file in enumerate(input.files):
        segments.append(
            Segment(
                label=f"file:{file.path}",
                text=file.text,
                kind=SegmentKind.context,
                priority=index,
                header=f"Context file: {file.path}\n",
            )
        )
    if input.context is not None and input.context.strip():
        segments.append(
            Segment(
                label="stdin",
                text=input.context,
                kind=SegmentKind.context,
                priority=len(input.files),
                header="Additional context:\n",
            )
        )
    # The schema's instruction is REQUIRED, like the prompt: the model has to
    # see the shape it must answer in, and the reducer may never trim it away
    # (finding 1 of the PR #48 review).
    prompt = input.prompt
    if input.schema is not None:
        prompt += instruction(input.schema)
    segments.append(Segment(label="prompt", text=prompt, kind=SegmentKind.required))
    return Message(tuple(segments))


# ---------------------------------------------------------------------------
# The turn, with the #33 retry
# ---------------------------------------------------------------------------


async def send_with_reduction(
    message: Message,
    ports: Ports,
    *,
    deadline: Deadline,
    images: Sequence[str] = (),
    request_id: str | None = None,
) -> str:
    """Send `message`, cutting context only on a confirmed too-long rejection.

    The only permission to send again is `PromptRejectedTooLong`, raised by the
    port when ChatGPT visibly refused this attempt for its size: nothing
    reached the conversation, so the retry is the caller's request sent once
    more with less context, not a second prompt (corpus cases 8.1, 8.4).

    The number of attempts is `REDUCTION_SCHEDULE` and the time is the
    caller's own budget, shared by every attempt. A rejection that survives
    the schedule is terminal and says what to do (case 8.5).
    """
    attempts = _attempts(message, ports, request_id=request_id)
    try:
        # The port holds the shared tab for the whole sequence (PR #48 review,
        # finding 4); this layer owns only which attempts are offered, and the
        # deadline that all of them share (finding 2 of the second round).
        return await ports.prompt.send_attempts(attempts, deadline=deadline, images=images)
    except StopAsyncIteration:
        raise AssertionError("the reduction schedule is empty") from None


async def _attempts(
    message: Message, ports: Ports, *, request_id: str | None
) -> AsyncIterator[str]:
    """The payloads of one logical request, in the order they may be sent.

    The whole retry policy is here, and it needs no feedback to decide: each
    attempt is only offered when it is strictly smaller than the one before it,
    so a step whose omission marker outweighs the text it hides is never sent
    twice (PR #48 review, finding 5). The channel stops asking as soon as an
    attempt is accepted — only a `PromptRejectedTooLong` makes it ask again,
    which is what keeps every other failure from ever causing a resend.

    Running out of attempts is the terminal error of case 8.5, raised here so
    the caller gets a typed, actionable answer instead of a bare StopAsyncIteration.
    """
    previous: Message = message
    last = len(REDUCTION_SCHEDULE)
    for attempt in range(1, last + 1):
        plan = reduce_message(message, attempt)
        if plan.changed:
            for omission in plan.omissions:
                _diagnostic(ports, omission.describe())
            if ports.receipts is not None and request_id is not None:
                omitted = sum(one.omitted for one in plan.omissions)
                try:
                    ports.receipts.note_attempt(request_id, attempt, omitted)
                except ReceiptWriteError as exc:
                    # The counter is diagnostic: a receipt that cannot record
                    # it does not stop the turn (PR #48 review, issue 3).
                    _diagnostic(ports, f"warning: the attempt count could not be recorded: {exc}")
        payload = plan.message.render()
        if attempt > 1 and len(payload) >= len(previous.render()):
            raise _exhausted_from_schedule()
        previous = plan.message
        if attempt > 1:
            _diagnostic(ports, f"attempt {attempt}: sending {len(payload)} characters")
        yield payload
    raise _exhausted_from_schedule()


def _exhausted_from_schedule() -> AppError:
    """The schedule ran out: the prompt itself is larger than ChatGPT accepts."""
    return AppError(
        ErrorKind.not_submitted,
        "ChatGPT rejected this message as too long, and it cannot be made smaller by "
        "trimming context. Shorten the prompt, or pass less with --file / stdin. "
        "Nothing was sent.",
        submitted=Submitted.no,
    )


# ---------------------------------------------------------------------------
# The use case
# ---------------------------------------------------------------------------


async def execute(input: AskInput, ports: Ports) -> CommandOutcome:
    """One plain ask: one envelope, whatever happens."""
    if input.request_id is not None and ports.receipts is not None:
        try:
            claimed = ports.receipts.claim(input.request_id)
        except ReceiptWriteError as exc:
            # The request could not even be recorded, so nothing was sent: the
            # honest answer says so, and the id stays unusable until its
            # receipt is readable again (PR #48 review, issue 3).
            return _persistence_failure(exc)
        if not claimed:
            return _duplicate(input.request_id)
    try:
        images = check_images(input.images)
        message = message_for(input)
        deadline = Deadline.in_seconds(_timeout_of(ports))
        reply = await send_with_reduction(
            message,
            ports,
            deadline=deadline,
            images=images,
            request_id=input.request_id,
        )
    except AppError as exc:
        return _finish(input, ports, _failure(exc))
    outcome = envelope_for(reply, input.schema)
    return _finish(input, ports, outcome)


def _timeout_of(ports: Ports) -> float:
    """The turn budget the port was built with."""
    return float(ports.prompt.timeout)


def _finish(input: AskInput, ports: Ports, outcome: CommandOutcome) -> CommandOutcome:
    """Stamp the request id, and close the receipt with what happened."""
    conversation = ports.prompt.conversation_id
    tagged = outcome if input.request_id is None else _with_request_id(outcome, input.request_id)
    if tagged.conversation_id is None and conversation is not None:
        tagged = _with_conversation(tagged, conversation)
    if input.request_id is not None and ports.receipts is not None:
        # One write, not two: the store reads the receipt, decides whether the
        # prompt was sent and saves the end state in one locked operation. A
        # reply that failed to parse still means the prompt reached ChatGPT,
        # and the receipt has to say so (PR #48 review, finding 1).
        try:
            ports.receipts.finish(
                input.request_id,
                status=str(tagged.status),
                submitted=tagged.error.submitted if tagged.error else None,
                error=tagged.error,
                conversation_id=tagged.conversation_id,
            )
        except ReceiptWriteError as exc:
            # The answer is the answer — but the receipt that records it is
            # not on disk, so the request's state is not durable and the
            # caller has to hear that (PR #48 review, issue 3).
            _diagnostic(ports, f"warning: the request state could not be saved: {exc}")
            # The diagnostic is only a diagnostic: a stderr that fails must
            # not take the report of the failure with it. The outcome says
            # what happened as well (review, round fifteen).
            tagged = _receipt_not_saved(tagged, exc)
    return tagged


def _receipt_not_saved(outcome: CommandOutcome, exc: Exception) -> CommandOutcome:
    """The outcome of a turn whose receipt could not be written.

    The reply is the reply: it came back, and it stays. What was lost is
    the record of the request -- the state of this request id is not on
    disk, and the caller has to hear that, whether or not stderr works
    (review, round fifteen).

    `submitted` is what really happened to the prompt: a reply came back,
    so it was sent; a turn that failed keeps its own answer about it.
    """
    message = f"the request state could not be saved: {exc}"
    submitted = Submitted.yes
    if outcome.status not in (
        RequestStatus.completed,
        RequestStatus.unparseable,
        RequestStatus.schema_violation,
    ):
        submitted = Submitted.unknown
    if outcome.error is not None:
        message = f"{outcome.error.message}; {message}"
        if outcome.error.submitted is not None:
            submitted = outcome.error.submitted
    return CommandOutcome(
        status=RequestStatus.failed,
        result=outcome.result,
        error=ErrorInfo(kind=ErrorKind.error, message=message, submitted=submitted),
        conversation_id=outcome.conversation_id,
        request_id=outcome.request_id,
        text=outcome.text,
        stderr=outcome.stderr,
        extra=outcome.extra,
        exit_override=outcome.exit_override,
    )


def _with_request_id(outcome: CommandOutcome, request_id: str) -> CommandOutcome:
    return CommandOutcome(
        status=outcome.status,
        result=outcome.result,
        error=outcome.error,
        conversation_id=outcome.conversation_id,
        request_id=request_id,
        text=outcome.text,
        stderr=outcome.stderr,
        extra=outcome.extra,
        exit_override=outcome.exit_override,
    )


def _with_conversation(outcome: CommandOutcome, conversation_id: str) -> CommandOutcome:
    return CommandOutcome(
        status=outcome.status,
        result=outcome.result,
        error=outcome.error,
        conversation_id=conversation_id,
        request_id=outcome.request_id,
        text=outcome.text,
        stderr=outcome.stderr,
        extra=outcome.extra,
        exit_override=outcome.exit_override,
    )


def _persistence_failure(exc: ReceiptWriteError) -> CommandOutcome:
    """The request could not be recorded, so nothing was sent.

    `submitted=no` is a fact here, not a guess: the claim is what comes
    before the prompt leaves, and it is the claim that failed.
    """
    return CommandOutcome(
        status=RequestStatus.failed,
        error=ErrorInfo(
            kind=ErrorKind.error,
            message=f"the request could not be recorded: {exc}",
            submitted=Submitted.no,
        ),
    )


def _duplicate(request_id: str) -> CommandOutcome:
    """The id already names a request that may have reached ChatGPT.

    `submitted` describes the EARLIER request — the one a caller must not
    resend — not this refused call, which sent nothing.
    """
    return CommandOutcome(
        status=RequestStatus.duplicate,
        request_id=request_id,
        error=ErrorInfo(
            kind=ErrorKind.duplicate_request,
            message=(
                f"request {quoted(request_id)} already exists; not sending it again. "
                f"Look it up with: chatgpt-use status {request_id}"
            ),
            submitted=Submitted.unknown,
        ),
    )


def plain_envelope(text: str) -> CommandOutcome:
    return CommandOutcome(status=RequestStatus.completed, result={"text": text})


def envelope_for(reply: str, schema: Schema | None) -> CommandOutcome:
    """The envelope for a reply: plain text, or validated JSON.

    A reply that is not one JSON value is `unparseable`; one that is but does
    not validate is `schema_violation`. Neither asks the model to try again:
    a repair turn is another paid turn the caller did not ask for, and #33
    says schema violations stay terminal.
    """
    if schema is None:
        return plain_envelope(reply)
    try:
        value = extract_value(reply)
    except ValueError as why:
        return CommandOutcome(
            status=RequestStatus.unparseable,
            # The contract's `unparseable` envelope carries no `submitted`: the
            # reply exists but is not a value, which the raw text already says.
            error=ErrorInfo(kind=ErrorKind.unparseable, message=str(why)),
            extra={"raw": reply},
        )
    errors = schema.errors(value)
    if not errors:
        return CommandOutcome(
            status=RequestStatus.completed,
            result=value if isinstance(value, dict) else {"value": value},
        )
    return CommandOutcome(
        status=RequestStatus.schema_violation,
        result=value if isinstance(value, dict) else {"value": value},
        extra={
            "errors": [one.to_json() for one in errors],
            "raw": reply,
        },
    )


def _failure(error: AppError) -> CommandOutcome:
    return CommandOutcome(
        status=error.status,
        error=ErrorInfo(kind=error.kind, message=error.message, submitted=error.submitted),
    )
