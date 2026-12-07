"""The application use cases: one typed request in, one command outcome out.

The CLI never owns a browser, a filesystem or a server: it builds a request and
calls `execute`. The ported behaviour lands here, one command at a time, in the
issues the migration plan names.

`execute` is async and every use case below it is async, because the channel
is: one event loop runs the whole command, and a use case that needs a turn
awaits it. The previous shape wrapped a sync `execute` in `asyncio.run` at the
CLI and again inside `refresh`, which is a loop inside a loop.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractContextManager as ContextManager
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, Protocol

import anyio

from ..domain.defaults import CONNECTORS_SETTINGS_URL
from ..domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from ..domain.models import (
    CommandOutcome,
    ConversationStoreError,
    ErrorInfo,
    OwnerState,
    Receipt,
    validate_conversation_name,
)
from ..domain.structured import Schema, load_schema
from ..domain.turn import RefreshOutcome
from . import ask, lifecycle, workflows
from .channel import Channel
from .ports import ProcessRunner, ReviewWorkspacePort
from .requests import (
    AgentMcpRequest,
    AskRequest,
    CancelRequest,
    ChannelOptions,
    CommandRequest,
    HandoffRequest,
    InitRequest,
    McpRequest,
    RefreshRequest,
    ResumeRequest,
    ReviewRequest,
    RunRequest,
    ServeRequest,
    StatusRequest,
    UpgradeRequest,
    WorkRequest,
)
from .serve import ServePorts
from .serve import run as run_serve
from .upgrade import UpgradePorts
from .upgrade import run as run_upgrade

__all__ = [
    "AgentWorkflowPorts",
    "ChannelFactory",
    "ConversationRepository",
    "HandoffPorts",
    "LifecyclePorts",
    "McpServerPort",
    "PendingPortError",
    "Ports",
    "execute",
]


class PendingPortError(RuntimeError):
    """The command's behaviour has not been ported to Python yet."""


class ChannelFactory(Protocol):
    """Builds the channel a command drives.

    The keyword arguments are optional browser-session wiring for a named
    conversation pin. They are keyword-only so existing single-argument test
    doubles still type-check via structural subtyping.
    """

    def __call__(
        self,
        options: ChannelOptions,
        *,
        conversation_id: str | None = None,
        on_latch: Callable[[str], None] | None = None,
    ) -> Channel: ...


class ConversationRecord(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def conversation_id(self) -> str: ...


class LockedConversation(Protocol):
    def load(self) -> ConversationRecord | None: ...

    def ensure(self, conversation_id: str) -> ConversationRecord: ...


class ConversationRepository(Protocol):
    def locked(
        self, name: str, *, timeout: float | None = None
    ) -> ContextManager[LockedConversation]: ...


class ReceiptStore(Protocol):
    """The receipts, as the use cases need them.

    The store owns the receipt lifecycle: the use cases say what happened, and
    the store decides what the receipt becomes. There is no `save` here — a
    receipt is not written by hand (PR #48 review, issue 1).
    """

    def load(self, request_id: str) -> Receipt | None: ...

    def owner(self, receipt: Receipt) -> OwnerState: ...

    def cancel_marker(self, request_id: str, token: str) -> object: ...

    def claim(
        self, request_id: str, *, owner: str | None = None, token: str | None = None
    ) -> bool: ...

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
class AgentWorkflowPorts:
    """What `run` and `review` drive the local tools with.

    The three belong together: a catalog without an executor offers the model
    tools it cannot run, and an executor without a workspace would let
    `review` read the user's own tree instead of the throwaway checkout. A
    bundle is complete or absent — there is no half-wired agent workflow.
    """

    #: The local tool catalog, injected so this layer stays free of
    #: `adapters.tools` (issue #17).
    tool_specs: workflows.SpecsForProfile
    tool_executor: workflows.ToolExecutorFactory
    #: The throwaway worktree `review` reads (`ports.ReviewWorkspacePort`).
    workspace: ReviewWorkspacePort


@dataclass(frozen=True, slots=True)
class HandoffPorts:
    """What `handoff` runs the external command with."""

    #: The external-command runner (`ports.ProcessRunner`).
    runner: ProcessRunner


@dataclass(frozen=True, slots=True)
class McpServerPort:
    """What `mcp` and `agent-mcp` run the servers with."""

    #: The servers are adapters: the composition root owns them.
    server: Callable[[Any], Awaitable[CommandOutcome]]


@dataclass(frozen=True, slots=True)
class LifecyclePorts:
    """What `status`, `resume`, `cancel` and `init` need."""

    receipts: ReceiptStore
    #: `init`: writes the MCP auth token.
    init: Callable[[Any], CommandOutcome]


@dataclass(frozen=True, slots=True)
class Ports:
    """The outside world the use cases may reach.

    The composition root fills it with the real adapters; a use case never
    imports the infrastructure itself.

    The dependencies are grouped into bundles, one per command family, and a
    bundle is complete or absent: a use case can no longer be handed half of
    what it needs (a server that was never wired, a catalog without the
    executor that runs it).
    """

    upgrade: UpgradePorts
    #: The HTTP server the `serve` endpoint runs on. It arrives as a port so
    #: the application layer never imports the adapter that owns Litestar.
    #: `None` means the server was not wired: a command that does not need
    #: it may still run.
    serve: ServePorts | None = None
    #: `status`, `resume`, `cancel` and `init`.
    lifecycle: LifecyclePorts | None = None
    #: `run` and `review`: the local tools and the throwaway worktree.
    agent: AgentWorkflowPorts | None = None
    #: `handoff`: the external-command runner.
    handoff: HandoffPorts | None = None
    #: `mcp` and `agent-mcp`: the two servers.
    mcp: McpServerPort | None = None
    say: Callable[[str], None] = field(default=print)


#: The issue that owns each command's behaviour (docs/migration-plan.md).
_OWNER_ISSUES = {
    "run": 17,
    "review": 17,
    "work": 17,
    "handoff": 17,
    "refresh": 15,
    "serve": 19,
    "mcp": 18,
    "agent-mcp": 18,
    "init": 18,
    "upgrade": 7,
}


async def execute(
    request: CommandRequest,
    *,
    channel: ChannelFactory,
    ports: Ports | None = None,
    conversations: ConversationRepository | None = None,
) -> CommandOutcome:
    """Run one command request.

    Async because the caller already owns an event loop — the CLI takes the
    lifecycle hold inside `asyncio.run`, and a signal has to be able to stop
    the child a turn started (#36, #38). A command that looped its own on top
    of that one (`asyncio.run` inside `asyncio.run`) could not run at all.
    """
    if isinstance(request, UpgradeRequest):
        if ports is None:
            raise PendingPortError("upgrade is not wired to its ports yet")
        return run_upgrade(request, ports.upgrade)
    if isinstance(request, ServeRequest):
        if ports is None or ports.serve is None:
            raise PendingPortError("serve is not wired to its ports yet")
        return await run_serve(request, ports.serve)
    if isinstance(request, RefreshRequest):
        return await _refresh(request, channel)
    if isinstance(request, AskRequest):
        return await _ask(request, channel, ports, conversations)
    if isinstance(request, StatusRequest):
        return lifecycle.status(request.request_id, receipts=_receipts(ports))
    if isinstance(request, ResumeRequest):
        try:
            schema = _schema(request.output_schema)
        except AppError as exc:
            # The same `schema_error` envelope `ask` reports, and no browser.
            return _failure(exc)
        return await lifecycle.resume(
            request.request_id,
            receipts=_receipts(ports),
            channel=channel(_resume_options(request)),
            schema=schema,
            say=_say(ports),
        )
    if isinstance(request, CancelRequest):
        return await lifecycle.cancel(
            request.request_id,
            receipts=_receipts(ports),
            channel=channel(_cancel_options(request)),
            say=_say(ports),
        )
    if isinstance(request, (RunRequest, ReviewRequest, WorkRequest)):
        return await _agent_command(request, channel, ports, conversations)
    if isinstance(request, HandoffRequest):
        if ports is None or ports.handoff is None:
            raise PendingPortError("the process runner is not wired")
        return await workflows.run_handoff(request, runner=ports.handoff.runner, say=_say(ports))
    if isinstance(request, InitRequest):
        if ports is None or ports.lifecycle is None:
            raise PendingPortError("the auth store is not wired")
        return ports.lifecycle.init(request)
    if isinstance(request, (McpRequest, AgentMcpRequest)):
        # The servers are adapters: the composition root owns them.
        if ports is None or ports.mcp is None:
            raise PendingPortError("the server is not wired to its ports yet")
        return await ports.mcp.server(request)
    issue = _OWNER_ISSUES.get(request.command)
    raise PendingPortError(
        f"{request.command} is not ported to Python yet" + (f" (issue #{issue})" if issue else "")
    )


def _receipts(ports: Ports | None) -> lifecycle.Receipts:
    if ports is None or ports.lifecycle is None:
        raise PendingPortError("the receipt store is not wired")
    return ports.lifecycle.receipts  # ty: ignore[invalid-explicit-return]


def _receipt_store(ports: Ports | None) -> ReceiptStore | None:
    """The receipt store, when the lifecycle bundle is wired.

    `ask` runs without one: a receipt is what a caller polls afterwards, and
    a plain ask has nothing to poll.
    """
    if ports is None or ports.lifecycle is None:
        return None
    return ports.lifecycle.receipts


async def _agent_command(
    request: Any,
    channel: ChannelFactory,
    ports: Ports | None,
    conversations: ConversationRepository | None = None,
) -> CommandOutcome:
    """`run`, `review` and `work`: the workflows that drive local tools."""
    if ports is None or ports.agent is None:
        raise PendingPortError("the local tools are not wired to their ports yet")
    agent = ports.agent
    say = _say(ports)
    if isinstance(request, RunRequest):
        return await workflows.run_run(
            request,
            channel_factory=channel,
            tool_executor=agent.tool_executor,
            specs_for_profile=agent.tool_specs,
            say=say,
        )
    if isinstance(request, ReviewRequest):
        return await _review_command(request, channel, agent, say, conversations)
    return await workflows.run_work(request, channel_factory=channel, say=say)


async def _review_command(
    request: ReviewRequest,
    factory: ChannelFactory,
    agent: AgentWorkflowPorts,
    say: Callable[[str], None],
    conversations: ConversationRepository | None,
) -> CommandOutcome:
    """`review`, with or without a named conversation.

    A named conversation is the contract `ask` already has: the name maps
    to a ChatGPT conversation id under ~/.chatgpt-use/conversations/, and the
    mapping is resolved and persisted under a lock of that name. Two reviews
    of the same key therefore share ONE conversation instead of racing to
    create a second one, and the id is written down as soon as ChatGPT has
    one.
    """
    if request.dry_run:
        # A preview opens nothing: no chat, no conversation, nothing persisted
        # (issue #72). The named conversation is only used by a real run.
        return await workflows.run_review(
            request,
            channel_factory=factory,
            tool_executor=agent.tool_executor,
            specs_for_profile=agent.tool_specs,
            workspace=agent.workspace,
            say=say,
        )
    if request.conversation is None:
        return await workflows.run_review(
            request,
            channel_factory=factory,
            tool_executor=agent.tool_executor,
            specs_for_profile=agent.tool_specs,
            workspace=agent.workspace,
            say=say,
        )
    name = request.conversation
    try:
        validate_conversation_name(name)
    except ValueError as exc:
        return _failure_of(exc)
    if conversations is None:
        return _failure_of(
            AppError(
                ErrorKind.error,
                "named conversations are not wired in this runtime",
                submitted=Submitted.no,
            )
        )
    try:
        saved = _Saved()
        async with _named_lock(
            conversations, name, float(request.channel.timeout), saved.writes
        ) as convo:
            record = await anyio.to_thread.run_sync(convo.load)
            conversation_id = record.conversation_id if record is not None else None
            outcome = await workflows.run_review(
                request,
                channel_factory=_pinned(factory, convo, conversation_id, saved),
                tool_executor=agent.tool_executor,
                specs_for_profile=agent.tool_specs,
                workspace=agent.workspace,
                say=say,
            )
            return await _saved_or_failed(outcome, convo, saved, name, say)
    except TimeoutError as exc:
        return _failure_of(
            AppError(
                ErrorKind.busy,
                str(exc) or f"conversation {name!r} is busy",
                submitted=Submitted.no,
            )
        )
    except (AppError, OSError, ConversationStoreError, ValueError) as exc:
        return _failure_of(exc)


@asynccontextmanager
async def _named_lock(
    conversations: ConversationRepository,
    name: str,
    timeout: float,
    writes: _Writes | None = None,
) -> AsyncGenerator[LockedConversation]:
    """Hold the name lock without blocking the event loop.

    The lock is the repository's own file lock: an OS-level flock that keeps
    other *processes* out. Waiting for it is a blocking wait, and this code
    runs on the event loop of a server that may be serving other requests —
    so the wait happens in a worker thread and the loop keeps running
    (review, round four: a second request in the same loop must not be
    blocked by a first one waiting for the name lock).
    """
    lock = conversations.locked(name, timeout=timeout)
    convo = await anyio.to_thread.run_sync(lock.__enter__)
    try:
        yield convo
    finally:
        try:
            # The lock covers the whole lifecycle of the name, and the write
            # of the id is part of it: a lock that is released while the
            # write is still running lets the next request read a mapping
            # that is not on the disk yet -- and create a second
            # conversation (review, round ten).
            if writes is not None:
                await writes.wait()
        finally:
            # The lock releases itself; it never swallows an exception, so
            # the exit is resumed plainly and the error in flight keeps its
            # own traceback.
            await anyio.to_thread.run_sync(lock.__exit__, None, None, None)


class _Writes:
    """The writes of the conversation id that are still in flight.

    The write happens in a worker thread -- the disk does not stop the event
    loop -- and the outcome waits for it: a save that failed is reported,
    not forgotten.

    A request that was cancelled waits for its write as well: the mapping
    has to reach the disk (or fail) before the name is released, or the next
    request of that name reads a mapping that is not there yet (review,
    round ten).
    """

    def __init__(self) -> None:
        self.writes: list[_Write] = []

    def add(self, write: _Write) -> None:
        """Remember a write that was started."""
        self.writes.append(write)

    async def wait(self) -> None:
        """Wait for every write, even when the caller was cancelled.

        The cancellation is kept and raised again at the end: the write is
        finished either way, and the caller still learns that it was
        cancelled.
        """
        cancelled: asyncio.CancelledError | None = None
        for write in self.writes:
            while not write.done():
                try:
                    await write.wait()
                except asyncio.CancelledError as exc:
                    # The caller was cancelled, but the write must finish:
                    # the name is released only when the mapping is on the
                    # disk. The cancellation is raised again at the end.
                    cancelled = exc
                except Exception:
                    # The write failed: the caller reports that, and the
                    # other writes still have to be waited for.
                    break
        if cancelled is not None:
            raise cancelled


class _Saved:
    """What the latch did with the conversation id it found.

    The id is written down as soon as ChatGPT has one, and a write that
    fails is kept here rather than swallowed: a name that is not on disk
    means the next run of that name creates a second conversation.
    """

    def __init__(self) -> None:
        self.conversation_id: str | None = None
        self.error: Exception | None = None
        #: The writes the latch started, in worker threads. The outcome
        #: waits for them: a save that failed is reported, not forgotten --
        #: and the disk does not block the event loop while it is busy
        #: (review, round nine).
        self.writes = _Writes()


class _Write:
    """One write of a conversation id, running in a worker thread.

    The write is waited for twice, and the two waits need different things:
    the outcome has to know what the write said, and the name lock must not
    be released before the worker thread is really done.

    The completion is therefore tracked in the THREAD, not in the asyncio
    wrapper the executor hands back. A cancelled caller cancels that
    wrapper, and a wrapper that says "done" is not a disk that has the
    mapping: the name would be released while the worker is still writing,
    and the next request of that name would read a mapping that is not
    there yet (review, round eleven).
    """

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        self._loop = loop
        self._on_error = on_error
        self._done = asyncio.Event()
        #: What the write said, once it is over.
        self.error: Exception | None = None

    def done(self) -> bool:
        """Is the worker thread really through with the write?"""
        return self._done.is_set()

    def finish(self, error: Exception | None) -> None:
        """The write is over: say what it said."""
        self.error = error
        try:
            if error is not None and self._on_error is not None:
                # The diagnostic callback is a WARNING, not a part of the
                # write: a warning that fails must not keep the write from
                # being over. A write that never finishes would hold the
                # name lock for good (review, round twelve). The warning
                # itself failed: the error the write said is still the
                # error of the write, and the outcome says so. A broken
                # stderr is not a second failure to report.
                with suppress(Exception):
                    self._on_error(error)
        finally:
            self._done.set()

    async def wait(self) -> None:
        """Wait for the write to be over.

        A cancellation of the caller is not a cancellation of the write: the
        write is waited for, and the cancellation is the caller's own.
        """
        await self._done.wait()

    def __await__(self) -> Any:
        return self.wait().__await__()


def _save_in_background(
    convo: object,
    conversation_id: str,
    on_error: Callable[[Exception], None] | None = None,
) -> _Write:
    """The write of the id, in a worker thread.

    A file write with an fsync in it can take a while, and the event loop of
    a server that serves other requests must keep running while it does
    (review, round nine). The write is awaited before the outcome is built:
    the write is not fire-and-forget -- a save that failed is reported.
    """
    loop = asyncio.get_running_loop()
    write = _Write(loop, on_error)

    def work() -> None:
        try:
            convo.ensure(conversation_id)  # ty: ignore[missing-attribute]
        except BaseException as exc:
            # A write that failed is reported; a write that died is a
            # failure too, and it is reported as one.
            failure = exc if isinstance(exc, Exception) else RuntimeError(repr(exc))
            loop.call_soon_threadsafe(write.finish, failure)
            return
        loop.call_soon_threadsafe(write.finish, None)

    loop.run_in_executor(None, work)
    return write


def _pinned(
    factory: ChannelFactory,
    convo: object,
    conversation_id: str | None,
    saved: _Saved,
) -> Callable[[Any], Any]:
    """The channel factory, pinned to the named conversation.

    The id is persisted as soon as ChatGPT has one: the latch fires the
    first time the conversation is identified, which is when a NEW
    conversation gets its id — so a run that dies later still leaves the
    mapping behind, and a later run reuses that conversation.

    A save that fails is kept in `saved`: the caller reports it in the
    outcome, because a warning on stderr is not a report (issue #71).
    """

    def build(options: Any) -> Any:
        def on_latch(cid: str) -> None:
            saved.conversation_id = cid
            # The write is a file write with an fsync in it: it belongs to a
            # worker thread, so a server that serves other requests keeps
            # serving them while the disk is busy. The outcome waits for the
            # write -- a save that failed is reported, not forgotten. The
            # report waits for the retry: a write that failed once and then
            # worked is not a failure of the name (review, round fifteen).
            write = _save_in_background(convo, cid)
            saved.writes.add(write)

        return factory(options, conversation_id=conversation_id, on_latch=on_latch)

    return build


async def _saved_or_failed(
    outcome: CommandOutcome,
    convo: object,
    saved: _Saved,
    name: str,
    say: Callable[[str], None],
) -> CommandOutcome:
    """The outcome of a review whose name could not be saved.

    The write is tried once more: a disk that was busy for a moment is
    not a disk that is broken. What is left is a failure of this run, and
    it says what is true: the conversation was created, and only the local
    binding to the name could not be confirmed as durably saved — so the
    prompt WAS sent, and the next run of this name may create another
    conversation.
    """
    # The write of the id is waited for: it may still be running, and what
    # it says is part of the outcome.
    for write in saved.writes.writes:
        await write.wait()
        if write.error is not None and saved.error is None:
            saved.error = write.error
    if saved.error is None:
        return outcome
    if saved.conversation_id is not None:
        # The write is tried once more: a disk that was busy for a moment is
        # not a disk that is broken. When the retry works, the name IS on the
        # disk: the write that failed once is not a failure of the name, and
        # nothing is warned about (review, rounds fourteen and fifteen).
        retry = await _write_again(convo, saved.conversation_id)
        if retry is None:
            return outcome
    # The name could not be saved. The warning is said ONCE, and it is said
    # now that the retry has told us how the write ended (review, round
    # fifteen).
    with suppress(Exception):
        say(f"warning: the conversation name could not be saved: {saved.error}")
    message = (
        f"the conversation name {name!r} could not be saved: {saved.error}. The "
        "mapping could not be confirmed as durably saved."
    )
    if outcome.error is not None:
        message = f"{outcome.error.message}; {message}"
    submitted = Submitted.yes
    if outcome.status is not RequestStatus.completed:
        # The review failed for its own reason: its own answer about the
        # prompt is the honest one.
        submitted = outcome.error.submitted if outcome.error is not None else Submitted.unknown
    return CommandOutcome(
        status=RequestStatus.failed,
        text=outcome.text or "",
        error=ErrorInfo(kind=ErrorKind.error, message=message, submitted=submitted),
        conversation_id=outcome.conversation_id,
        request_id=outcome.request_id,
    )


async def _write_again(convo: object, conversation_id: str) -> Exception | None:
    """The write of the id, tried once more.

    A disk that was busy for a moment is not a disk that is broken. The
    retry is a second chance for the name, and what it says decides
    whether the name is on the disk (review, round fifteen). The error it
    said, or `None` when the write worked.
    """
    try:
        await anyio.to_thread.run_sync(
            convo.ensure,  # ty: ignore[missing-attribute]
            conversation_id,
        )
    except Exception as exc:
        return exc
    return None


def _say(ports: Ports | None) -> Callable[[str], None]:
    """Where the diagnostics of a command go: stderr, never the envelope."""
    return ports.say if ports is not None else _diagnostic


def _diagnostic(line: str) -> None:
    print(line, file=sys.stderr)


def _schema(path: object) -> Schema | None:
    """The caller's `--output-schema`, or `None` when none was given.

    Raises `AppError` for every way the file can be wrong — missing, unreadable,
    not JSON, not a usable schema — so a caller can report it as the contract's
    `schema_error` instead of letting a traceback escape. It runs before the
    browser is opened: a bad schema must not cost a page load (PR #48 review,
    finding 3 of round five).
    """
    if path is None:
        return None
    from pathlib import Path

    try:
        text = Path(str(path)).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AppError(
            ErrorKind.schema_error,
            f"cannot read schema {path}: {exc}",
            submitted=Submitted.no,
            status=RequestStatus.schema_error,
        ) from None
    try:
        source = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AppError(
            ErrorKind.schema_error,
            f"schema {path} is not valid JSON: {exc}",
            submitted=Submitted.no,
            status=RequestStatus.schema_error,
        ) from None
    try:
        return load_schema(source)
    except ValueError as exc:
        raise AppError(
            ErrorKind.schema_error,
            f"schema {path}: {exc}",
            submitted=Submitted.no,
            status=RequestStatus.schema_error,
        ) from None


# `resume` and `cancel` open a plain chat: no project, no model picker, so the
# conversation is never re-filed and no account setting is touched.
def _resume_options(request: ResumeRequest) -> ChannelOptions:
    return _plain(request.channel)


def _cancel_options(request: CancelRequest) -> ChannelOptions:
    return _plain(request.channel)


def _plain(options: ChannelOptions) -> ChannelOptions:
    from dataclasses import replace

    return replace(options, project="", model=None)


async def _ask(
    request: AskRequest,
    factory: ChannelFactory,
    ports: Ports | None,
    conversations: ConversationRepository | None,
) -> CommandOutcome:
    """Send one ask and report one envelope.

    The stdin is read by the CLI (it owns the terminal); the files are read
    here, before the channel is opened, so a path that does not read costs no
    turn and no page load.
    """
    try:
        files = ask.read_context(request.files)
        schema = _schema(request.output_schema)
        if request.conversation is not None:
            validate_conversation_name(request.conversation)
    except (AppError, OSError, ValueError) as exc:
        return _asked(_failure_of(exc), request)
    if request.mode is not request.mode.__class__.ask:
        # A delegation mode prints a PACKET, not an envelope — even with
        # `--json`. The schema and the images are plain-ask only.
        return await workflows.run_ask_mode(
            mode=request.mode,
            prompt=request.prompt,
            files=files,
            stdin_text=getattr(request, "context", None),
            json_output=request.json_output,
            channel_options=request.channel,
            channel_factory=factory,
            say=_say(ports),
        )
    store = _receipt_store(ports)
    say = _say(ports)
    if request.conversation is None:
        return await _ask_once(request, factory, store, say, files, schema, None, None, _Writes())
    if conversations is None:
        return _asked(
            _failure(
                AppError(
                    ErrorKind.error,
                    "named conversations are not wired in this runtime",
                    submitted=Submitted.no,
                )
            ),
            request,
        )

    # Same-name invocations must not race to create or redirect a named
    # conversation. The global ChatGPT surface lock serializes turns, but the
    # mapping must be resolved and persisted under a name-specific lock so a
    # concurrent process cannot send into a freshly-created chat that loses the
    # name race.
    name = request.conversation
    try:
        writes = _Writes()
        async with _named_lock(
            conversations, name, float(request.channel.timeout), writes
        ) as convo:
            record = await anyio.to_thread.run_sync(convo.load)
            conversation_id = record.conversation_id if record is not None else None
            return await _ask_once(
                request, factory, store, say, files, schema, convo, conversation_id, writes
            )
    except TimeoutError as exc:
        return _asked(
            _failure_of(
                AppError(
                    ErrorKind.busy,
                    str(exc) or f"conversation {name!r} is busy",
                    submitted=Submitted.no,
                )
            ),
            request,
        )
    except (AppError, OSError, ConversationStoreError, ValueError) as exc:
        return _asked(_failure_of(exc), request)


def _asked(outcome: CommandOutcome, request: AskRequest) -> CommandOutcome:
    """The shape the CLI prints: an envelope for `--json`, text otherwise."""
    if request.json_output or request.output_schema is not None:
        return outcome
    reply: str | None = None
    if outcome.result is not None:
        value = outcome.result.get("text")
        if isinstance(value, str):
            reply = value
    if outcome.status is RequestStatus.completed and reply is not None:
        return CommandOutcome(status=outcome.status, text=reply)
    message = (
        outcome.error.message
        if outcome.error is not None
        else f"ask ended with status {outcome.status}"
    )
    # A run that failed but has a reply says both: the answer that came
    # back, and the failure that is really there. The answer is not thrown
    # away because something else went wrong (review, round fourteen).
    return CommandOutcome(
        status=outcome.status,
        error=outcome.error,
        stderr=f"error: {message}",
        text=reply,
    )


def _failure_of(exc: BaseException) -> CommandOutcome:
    if isinstance(exc, AppError):
        return _failure(exc)
    return CommandOutcome(
        status=RequestStatus.failed,
        error=ErrorInfo(kind=ErrorKind.error, message=str(exc)),
    )


async def _refresh(request: RefreshRequest, factory: ChannelFactory) -> CommandOutcome:
    """Re-sync a connector in the ChatGPT settings page.

    No chat, no project, no model picker — just a logged-in page to drive.
    The timeout floor is the Rust reference's: a refresh that runs out of
    time is not a refresh that never happened.
    """
    from dataclasses import replace

    options = replace(request.channel, project="", timeout=max(request.channel.timeout, 60))
    url = request.url or CONNECTORS_SETTINGS_URL
    try:
        outcome = await factory(options).refresh(request.connector, url)
    except AppError as exc:
        return _failure(exc)
    if not outcome.ok:
        return _failure(AppError(ErrorKind.error, _refresh_failed(request.connector, outcome)))
    return CommandOutcome(
        status=RequestStatus.completed,
        text=(
            f"opened {outcome.connector!r}, clicked {outcome.refresh!r}\n"
            "refresh: done — ChatGPT re-ran tools/list against the server."
        ),
    )


def _failure(exc: AppError) -> CommandOutcome:
    """A failure, as the envelope reports it."""
    return CommandOutcome(
        status=exc.status,
        error=ErrorInfo(kind=exc.kind, message=exc.message, submitted=exc.submitted),
    )


def _refresh_failed(connector: str, outcome: RefreshOutcome) -> str:
    """What a missed refresh says — and how to finish it by hand."""
    seen = " | ".join(outcome.controls) if outcome.controls else "(none)"
    return (
        f"refresh failed at step '{outcome.step}' for connector {connector!r}.\n"
        f"Finish manually: ChatGPT → Settings → Apps → {connector} → Refresh.\n"
        f"Controls I saw: {seen}"
    )


async def _ask_once(
    request: AskRequest,
    factory: ChannelFactory,
    store: object,
    say: Callable[[str], None],
    files: tuple[ask.ContextFile, ...],
    schema: Schema | None,
    convo: object | None,
    conversation_id: str | None,
    writes: _Writes,
) -> CommandOutcome:
    save_error: list[Exception] = []

    def on_latch(cid: str) -> None:
        if convo is None or request.conversation is None:
            return
        # The write is a file write with an fsync in it: it belongs to a
        # worker thread, so a server that serves other requests keeps
        # serving them while the disk is busy. The outcome waits for the
        # write -- a save that failed is reported, not forgotten.
        writes.add(_save_in_background(convo, cid))

    try:
        channel = factory(
            request.channel,
            conversation_id=conversation_id,
            on_latch=on_latch if request.conversation is not None else None,
        )
    except AppError as exc:
        return _asked(_failure_of(exc), request)
    outcome = await ask.execute(
        ask.AskInput(
            prompt=request.prompt,
            files=files,
            images=request.images,
            schema=schema,
            request_id=request.request_id,
        ),
        ask.Ports(
            prompt=channel,
            receipts=store,  # ty: ignore[invalid-argument-type]
            say=say,
        ),
    )
    for write in writes.writes:
        await write.wait()
        if write.error is not None:  # pragma: no cover - exercised through ask flow
            save_error.append(write.error)
    named = request.conversation is not None and convo is not None
    # The name reaches the disk through the write that latched the id.
    # That write is tried ONCE more when it failed -- a disk that was busy
    # for a moment is not a disk that is broken -- and NOT at all when it
    # worked: a second fsync that nobody asked for is a chance to fail for
    # nothing, and a failure there would report a save that did happen as
    # one that did not (review, round fourteen).
    needs_write = bool(save_error) or not writes.writes
    if named and channel.conversation_id and needs_write:
        first = save_error[0] if save_error else None
        error = await _write_again(convo, channel.conversation_id)
        if error is None:
            # The retry worked: the name IS on the disk, and a write that
            # failed once is not a failure of the name. Nothing is warned
            # about (review, round fifteen).
            return _asked(outcome, request)
        # The retry failed too. The FIRST failure is the honest one:
        # it is the write that lost the name, and the retry only says
        # that the disk is still unhappy. The outcome reports the
        # first (review, round fourteen).
        if first is None:
            first = error
        # The warning is a diagnostic, and a diagnostic that fails
        # must not replace the outcome that says what really
        # happened (review, round thirteen).
        with suppress(Exception):
            say(f"warning: the conversation name could not be saved: {first}")
        # The failure of the name reaches the outcome whatever the
        # turn did: a reply that could not be parsed, a schema that
        # did not validate, an incomplete answer -- the prompt was
        # sent, and the name is not on the disk, and the caller has
        # to hear both (review, round fourteen).
        return _asked(
            _name_not_saved(outcome, request, channel.conversation_id, first),
            request,
        )
    if save_error:
        # There was nothing to retry -- no id to write, or no name to write
        # it under -- so the failure of the write is the last word about the
        # name, and it is said ONCE (review, round fifteen).
        #
        # The warning is a DIAGNOSTIC, not a part of the outcome: a stderr
        # that fails must not take the answer of the turn with it, and it
        # must not swallow the failure the write said (review, round
        # thirteen).
        with suppress(Exception):
            say(f"warning: the conversation name could not be saved: {save_error[0]}")
    return _asked(outcome, request)


def _name_not_saved(
    outcome: CommandOutcome,
    request: AskRequest,
    conversation_id: str | None,
    error: Exception,
) -> CommandOutcome:
    """The outcome of an ask whose name could not be saved.

    The turn happened and the reply is what it is; what was lost is the
    local binding to the name. The outcome says both: the answer that came
    back, and the failure that is really there -- a caller that reads only
    the status would otherwise think that a reply came back and that the
    name was kept (review, round fourteen).

    `submitted` is what really happened to the prompt: a reply came back,
    so it was sent; a turn that did not get that far keeps its own answer
    about it.
    """
    message = f"the conversation name could not be saved: {error}"
    if outcome.error is not None:
        message = f"{outcome.error.message}; {message}"
    submitted = _submitted_by(outcome)
    return CommandOutcome(
        status=RequestStatus.failed,
        result=outcome.result,
        error=ErrorInfo(kind=ErrorKind.error, message=message, submitted=submitted),
        conversation_id=outcome.conversation_id or conversation_id,
        request_id=outcome.request_id or request.request_id,
        extra=outcome.extra,
    )


def _submitted_by(outcome: CommandOutcome) -> Submitted:
    """Did the prompt reach ChatGPT, according to the turn's own outcome?

    A reply that came back is a reply: an unparseable or a schema-invalid
    answer is still an answer, so the prompt was sent. A turn that failed
    before that keeps its own answer about it, and a turn that says nothing
    says `unknown` -- never `yes`, and never `no`.
    """
    if outcome.status is RequestStatus.completed:
        return Submitted.yes
    if outcome.status in (RequestStatus.unparseable, RequestStatus.schema_violation):
        return Submitted.yes
    if outcome.error is not None and outcome.error.submitted is not None:
        return outcome.error.submitted
    return Submitted.unknown
