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

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from ..domain.defaults import CONNECTORS_SETTINGS_URL
from ..domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from ..domain.models import CommandOutcome, ErrorInfo, OwnerState, Receipt
from ..domain.structured import Schema, load_schema
from ..domain.turn import RefreshOutcome
from . import ask, lifecycle
from .channel import Channel
from .requests import (
    AskRequest,
    CancelRequest,
    ChannelOptions,
    CommandRequest,
    RefreshRequest,
    ResumeRequest,
    ServeRequest,
    StatusRequest,
    UpgradeRequest,
)
from .serve import ServePorts
from .serve import run as run_serve
from .upgrade import UpgradePorts
from .upgrade import run as run_upgrade

__all__ = ["ChannelFactory", "PendingPortError", "Ports", "execute"]


class PendingPortError(RuntimeError):
    """The command's behaviour has not been ported to Python yet."""


#: What builds the channel a command drives. The application layer asks for
#: one; the composition root is what knows how to build it.
ChannelFactory = Callable[[ChannelOptions], Channel]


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
class Ports:
    """The outside world the use cases may reach.

    The composition root fills it with the real adapters; a use case never
    imports the infrastructure itself.
    """

    upgrade: UpgradePorts
    #: The HTTP server the `serve` endpoint runs on. It arrives as a port so
    #: the application layer never imports the adapter that owns Litestar.
    #: `None` means the server was not wired: a command that does not need
    #: it may still run.
    serve: ServePorts | None = None
    receipts: ReceiptStore | None = None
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
    request: CommandRequest, *, channel: ChannelFactory, ports: Ports | None = None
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
        return await _ask(request, channel, ports)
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
    issue = _OWNER_ISSUES.get(request.command)
    raise PendingPortError(
        f"{request.command} is not ported to Python yet" + (f" (issue #{issue})" if issue else "")
    )


def _receipts(ports: Ports | None) -> lifecycle.Receipts:
    if ports is None or ports.receipts is None:
        raise PendingPortError("the receipt store is not wired")
    return ports.receipts  # type: ignore[return-value]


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


async def _ask(request: AskRequest, factory: ChannelFactory, ports: Ports | None) -> CommandOutcome:
    """Send one ask and report one envelope.

    The stdin is read by the CLI (it owns the terminal); the files are read
    here, before the channel is opened, so a path that does not read costs no
    turn and no page load.
    """
    try:
        files = ask.read_context(request.files)
        schema = _schema(request.output_schema)
    except (AppError, OSError, ValueError) as exc:
        return _asked(_failure_of(exc), request)
    if request.mode is not request.mode.__class__.ask:
        raise PendingPortError(
            "ask --mode plan|review|debug|research is not ported to Python yet (issue #17)"
        )
    channel = factory(request.channel)
    store = ports.receipts if ports is not None else None
    say = _say(ports)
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
            receipts=store,  # type: ignore[arg-type]
            say=say,
        ),
    )
    return _asked(outcome, request)


def _asked(outcome: CommandOutcome, request: AskRequest) -> CommandOutcome:
    """The shape the CLI prints: an envelope for `--json`, text otherwise."""
    if request.json_output or request.output_schema is not None:
        return outcome
    if outcome.status is RequestStatus.completed and outcome.result is not None:
        text = outcome.result.get("text")
        if isinstance(text, str):
            return CommandOutcome(status=outcome.status, text=text)
    message = (
        outcome.error.message
        if outcome.error is not None
        else f"ask ended with status {outcome.status}"
    )
    return CommandOutcome(status=outcome.status, error=outcome.error, stderr=f"error: {message}")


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
