"""The agent workflows: `run`, `review`, `work`, `handoff`, `ask --mode`.

Each workflow takes an injected channel factory and the local tool executor
factory, so the application layer never builds a browser or a filesystem. The
composition root supplies both.

Transcribed from the Rust reference: `src/cmd/run.rs`, `review.rs`, `work.rs`,
`handoff.rs` and the delegation half of `ask.rs`.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Protocol

from ..domain.enums import DelegationMode, Executor, PermissionMode
from ..domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from ..domain.models import CommandOutcome, ErrorInfo
from ..domain.packets import DelegationPacket, DelegationVerdict
from . import delegation
from .agent_loop import RUN_EVIDENCE, AgentPorts, Send, review_evidence, run_agent_loop
from .cleanup import Cleanup, unclosed_executors
from .ports import ProcessRunner, ReviewWorkspace, ReviewWorkspacePort
from .requests import validate_chat_title
from .tool_protocol import system_prompt

__all__ = [
    "ChannelFactory",
    "ToolExecutorFactory",
    "run_ask_mode",
    "run_handoff",
    "run_review",
    "run_run",
    "run_work",
]

#: The seconds a title operation may spend on its own. It never exceeds
#: what is left of the operation the title belongs to.
TITLE_BUDGET = 30.0

#: What a close that could not stop everything is reported as.
CLOSE_FAILURE = "bash: could not stop all processes"

#: How many times a close is tried. A process that refused the first stop
#: may be gone by the next one, and a close that gives up after one attempt
#: leaves a process behind that nobody owns.
CLOSE_ATTEMPTS = 3

#: The seconds between two close attempts.
CLOSE_RETRY_DELAY = 0.2


class Session(Protocol):
    """One held browser session: the turn that runs messages in it."""

    @property
    def turn(self) -> Any: ...

    async def stop(self, conversation_id: str, *, budget: float) -> None: ...

    async def set_title(self, title: str, *, timeout: float) -> bool:
        """Set the visible title of the conversation, and report whether it stuck."""
        ...


class ChannelLike(Protocol):
    """The channel, as these workflows use it.

    `hold` is the one door: it opens the session once and hands it to the
    workflow, so every step of a run is a turn in the SAME conversation.
    """

    def hold(self) -> Any: ...


class ToolRunner(Protocol):
    def execute(self, name: str, arguments: dict[str, Any], *, call_id: str = "") -> Any: ...

    def close(self) -> bool:
        """Stop everything the runner owns, and say whether anything is left.

        The runner OWNS the processes its tool calls started, and the owner
        of a resource closes it: the workflow closes the executor on every
        path out of the run - the run finished, the run failed, the run was
        cancelled - and the answer says whether a process is still running.
        """
        ...


class ToolExecutorFactory(Protocol):
    def __call__(
        self,
        *,
        cwd: Path,
        permission_mode: PermissionMode,
        auto_approve: bool,
        profile: str,
    ) -> ToolRunner: ...


class SpecsForProfile(Protocol):
    def __call__(self, profile: str) -> list[dict[str, Any]]: ...


#: What builds a channel from the request's options.
ChannelFactory = Callable[[Any], ChannelLike]


# -- run --------------------------------------------------------------------


async def run_run(
    request: Any,
    *,
    channel_factory: ChannelFactory,
    tool_executor: ToolExecutorFactory,
    specs_for_profile: SpecsForProfile,
    say: Callable[[str], None],
) -> CommandOutcome:
    """Mode 2: ChatGPT drives local tools until it answers."""
    cwd = Path(request.cwd) if request.cwd is not None else Path.cwd()
    auto_approve = not request.approve
    #: The executor THIS run owns. It is closed on every path out of this
    #: function, and the close says whether it still owns a process.
    executor = tool_executor(
        cwd=cwd,
        permission_mode=request.permission_mode,
        auto_approve=auto_approve,
        profile="full",
    )
    cleanup = Cleanup()
    try:
        # Everything that follows the executor's creation happens INSIDE the
        # protected lifecycle: the catalog of the profile, the callback the
        # tool calls run through. A preparation that raises leaves an
        # executor behind, and an executor nobody closes owns processes
        # nobody stops.
        specs = specs_for_profile("full")
        execute = _threaded(executor)

        async def _scenario() -> CommandOutcome:
            """The run itself. A channel that could not be built is a failed run."""
            try:
                channel = channel_factory(request.channel)
            except Exception as exc:
                return CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
            async with channel.hold() as session:
                return await run_agent_loop(
                    request.task,
                    specs,
                    AgentPorts(
                        send=_sender(session),
                        execute=execute,
                        max_steps=request.max_steps,
                        say=say,
                        evidence=RUN_EVIDENCE,
                    ),
                )

        outcome = await _scenario()
    except Exception as exc:
        outcome = CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
    finally:
        # The executor is closed on EVERY path out of this function: the run
        # finished, the run failed, the run was cancelled. The close does not
        # raise over the failure of the run - the two are separate facts, and
        # the failure of the run is the one the caller is told about.
        cleanup.failures.extend(_close_runner(executor))
    if not cleanup.ok:
        _note(say, cleanup.reasons)
        return _cleanup_failure(outcome, cleanup.failures, _submission_state(outcome))
    return outcome


# -- review -----------------------------------------------------------------


async def run_review(
    request: Any,
    *,
    channel_factory: ChannelFactory,
    tool_executor: ToolExecutorFactory,
    specs_for_profile: SpecsForProfile,
    workspace: ReviewWorkspacePort,
    say: Callable[[str], None],
) -> CommandOutcome:
    """Code review in a throwaway worktree, with the read-only tool set.

    The user's working tree is never touched: the reviewer reads a detached
    worktree of HEAD with the uncommitted and untracked work copied in, and it
    is cleaned up on every exit unless `--keep`.

    Preparing the worktree is OFF THE EVENT LOOP and it takes a cancel flag
    (review R8). It copies the working tree, so on a large change it is the
    longest part of a review; on the loop it froze every other task including
    the cancellation itself, and no flag existed for `git` to poll, so a
    cancelled review kept copying while `finally` waited to delete the
    directory those commands were still using. Setting the flag in the
    `BaseException` arm is what turns "stop waiting" into "stop `git`":
    The preparation hands its result over even when the wait is abandoned:
    a cancellation drops the wait, not the work, and the worktree the thread
    goes on to build has to be removed too (review P2.1). The diagnostics
    below are inside the try, so a failure in one of them still cleans up
    (review P2.2).
    """
    asked_title = getattr(request, "chat_title", None)
    if asked_title is not None:
        try:
            validate_chat_title(asked_title)
        except ValueError as exc:
            # An empty title is a bad value, not a run to do: it is refused
            # before a browser opens or a worktree is prepared (review P2).
            return CommandOutcome(
                status=RequestStatus.failed,
                error=ErrorInfo(kind=ErrorKind.error, message=str(exc), submitted=Submitted.no),
            )
    import anyio

    cancel = threading.Event()
    # Where the PREPARED worktree is handed over.
    #
    # 'abandon_on_cancel=True' drops the WAIT when the run is cancelled, but
    # the thread keeps preparing: the worktree it builds would then exist with
    # nobody holding its name, and the cleanup below would have nothing to
    # remove. The thread hands its result over through this list, and the
    # cancelled path waits for it -- shielded, so the wait is not cancelled
    # too -- and removes what it produced (review P2.1).
    prepared: list[ReviewWorkspace] = []
    finished = threading.Event()

    def _prepare() -> None:
        try:
            prepared.append(workspace.prepare(Path.cwd(), request.base, cancelled=cancel))
        finally:
            finished.set()

    try:
        await anyio.to_thread.run_sync(_prepare, abandon_on_cancel=True)
    except BaseException as exc:
        cancel.set()
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(finished.wait)
        _cleanup(prepared, request.keep, say, workspace)
        if isinstance(exc, Exception):
            return CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
        raise
    if not prepared:
        return CommandOutcome(
            status=RequestStatus.failed,
            error=ErrorInfo(kind=ErrorKind.error, message="the review workspace was not prepared"),
        )
    ws = prepared[0]
    #: Whether the worktree has already been removed. The cleanup happens on
    #: every exit path, and the outcome has to know what it left behind --
    #: so it happens once, and the outcome is built from what it said.
    cleaned = False
    #: The executor THIS review owns. It is `None` until the review builds
    #: one, and `None` again once it is closed AND nothing is left: a close
    #: that could not stop a process keeps the executor, because the
    #: executor is the only thing that can stop it.
    executor: ToolRunner | None = None
    #: Whether the executor was closed already. The close happens once per
    #: path out of the review: a second attempt on the same path would stop
    #: the same process twice.
    closed = False

    def _close_executor() -> list[str]:
        """Close the executor, and report what it could not stop.

        The executor is closed ONCE: the first close is the one that counts,
        and the cleanup can run it on every path without stopping a process
        twice.

        A close that could not stop everything does NOT make the executor
        go away: it still owns the processes it could not stop, so it is
        kept, and the owner of the leftovers has it too and tries again. The
        reference is only dropped when the close CONFIRMED that nothing is
        left - otherwise a process would be left running with nobody able
        to stop it.
        """
        nonlocal executor, closed
        if executor is None or closed:
            return []
        runner = executor
        failures = _close_runner(runner)
        closed = True
        if not failures:
            executor = None
        return failures

    def _finish(outcome: CommandOutcome, submitted: Submitted) -> CommandOutcome:
        """Remove the worktree, close the executor, and report what is left.

        The two are INDEPENDENT: a worktree that could not be removed does
        not keep the executor open, and a process that could not be stopped
        does not keep the worktree on the disk.
        """
        nonlocal cleaned
        failures = list(_cleanup([ws], request.keep, say, workspace))
        cleaned = True
        failures.extend(_close_executor())
        return _cleanup_failure(outcome, failures, submitted)

    #: What the title of the conversation is doing.
    title_state = _Title()
    try:
        _note(
            say,
            f"reviewing {ws.changed_files} change(s) since {request.base} "
            f"({ws.merge_base[:12]}) in {ws.dir}",
        )
        if ws.excluded:
            # The worktree is deliberately smaller than the working tree: an
            # outward symlink would let the reviewer read a file outside the
            # repository, and a fifo or a device is not reviewable content. But
            # a review that quietly covered less than the tree claims coverage
            # it does not have, so the omission is named — once, up front,
            # where the user reads it — and repeated in the result.
            _note(
                say,
                f"NOT carried into the review worktree ({len(ws.excluded)}): "
                + ", ".join(ws.excluded),
            )
        if request.dry_run:
            # The preview of the FIRST message, built by the same functions the
            # real run uses: the same merge-base, the same task, the same
            # read-only catalog. Nothing is sent, so no channel is built and no
            # tool runs (issue #72).
            return _finish(
                _dry_run(request, ws, specs_for_profile, say),
                Submitted.no,
            )
        runner = tool_executor(
            cwd=ws.dir,
            permission_mode=PermissionMode.safe,
            auto_approve=True,
            profile="read-only",
        )
        executor = runner
        channel = channel_factory(request.channel)
        #: When the window was opened. Everything the run does shares the
        #: caller's budget, and what is left of it is what a later step
        #: may spend -- a step that starts after the budget is gone does
        #: not get a budget of its own.
        opened = time.monotonic()
        async with channel.hold() as session:
            title = request.chat_title
            if title and _conversation_id(session) is not None:
                # A REUSED conversation already exists, so it can be named
                # before the review starts: the chat the reviewer fills is
                # already the one the caller asked for. A title that cannot
                # be set fails the run here, before any prompt is sent.
                budget = _title_budget(request, opened)
                ok, detail = await _set_title(session, title, request, budget)
                if not ok:
                    return _finish(
                        CommandOutcome(
                            status=RequestStatus.failed,
                            error=ErrorInfo(
                                kind=ErrorKind.error,
                                message=f"the chat title could not be set: {detail}",
                                submitted=Submitted.no,
                            ),
                        ),
                        Submitted.no,
                    )
                title_state.titled = True
            elif title:
                # A NEW conversation gets its id with its first turn, and
                # the title is set the moment that id appears — the turn's
                # own latch says when. The review is not repeated and the
                # prompt is not sent again.
                _title_on_first_id(session, title, request, title_state)
            outcome = await run_agent_loop(
                _review_task(request.base, ws.merge_base, request.focus),
                specs_for_profile("read-only"),
                AgentPorts(
                    send=_sender(session),
                    execute=_threaded(runner),
                    max_steps=request.max_steps,
                    say=say,
                    evidence=review_evidence(_readable_paths(ws)),
                ),
            )
            if (
                title
                and not title_state.titled
                and title_state.error is None
                and _conversation_id(session) is not None
            ):
                # The latch never fired, but the conversation HAS an id: the
                # title is set now, so that a title that was asked for is a
                # title that is there.
                #
                # Without an id there is nothing to rename. The latch never
                # fired, so the prompt never reached a conversation of its
                # own; renaming then would burn the title budget looking for
                # a conversation that is not there, and would report the
                # failure of a conversation that does not exist. The outcome
                # keeps its own submission state instead.
                #
                # The rename spends what is LEFT of the caller's budget: a
                # rename that starts after the review has used the budget
                # up does not get a fresh one, and a budget that is spent
                # is reported -- a title that was asked for is either there
                # or it is a failure of the run.
                budget = _title_budget(request, opened)
                if budget <= 0:
                    title_state.error = "the budget was spent before the chat could be named"
                else:
                    ok, detail = await _set_title(session, title, request, budget)
                    if ok:
                        title_state.titled = True
                    else:
                        title_state.error = detail
        outcome = _with_exclusions(outcome, ws.excluded)
        if title_state.error is not None:
            return _finish(
                _title_failure(outcome, title_state.error, _submission_state(outcome)),
                _submission_state(outcome),
            )
        return _finish(outcome, _submission_state(outcome))
    except BaseException as exc:
        if isinstance(exc, Exception):
            outcome = CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
            if title_state.error is not None:
                return _finish(
                    _title_failure(outcome, title_state.error, _submission_state(outcome)),
                    _submission_state(outcome),
                )
            return _finish(outcome, _submission_state(outcome))
        raise
    finally:
        # `finally`, not an except arm: a cancelled run raises
        # `asyncio.CancelledError`, which is a `BaseException` and would slip
        # past `except Exception`, leaving the worktree registered on disk.
        # The worktree and the executor are released INDEPENDENTLY: one that
        # fails must not skip the other. The cleanup of a path that already
        # went through `_finish` has nothing left to do - both are done.
        if not cleaned:
            _cleanup([ws], request.keep, say, workspace)
        if not closed:
            _close_executor()


def _dry_run(
    request: Any,
    ws: ReviewWorkspace,
    specs_for_profile: SpecsForProfile,
    say: Callable[[str], None],
) -> CommandOutcome:
    """The exact first message a review would send, as the whole result.

    The payload is the text the agent loop sends as its first turn, built by
    the same system_prompt and the same read-only catalog — so what the
    caller inspects is what ChatGPT would receive, not a copy of it.
    """
    specs = specs_for_profile("read-only")
    task = _review_task(request.base, ws.merge_base, request.focus)
    payload = system_prompt(specs, task)
    names = ", ".join(str(spec.get("name", "")) for spec in specs)
    _note(say, f"dry-run: repository {Path.cwd()}")
    _note(say, f"dry-run: base {request.base}, merge-base {ws.merge_base}")
    _note(say, f"dry-run: {ws.changed_files} changed file(s), {len(ws.excluded)} excluded")
    if ws.excluded:
        _note(say, "dry-run: excluded " + ", ".join(ws.excluded))
    _note(say, f"dry-run: {len(specs)} tool(s): {names}")
    _note(
        say,
        f"dry-run: payload {len(payload)} characters, {len(payload.encode('utf-8'))} UTF-8 bytes",
    )
    return CommandOutcome(status=RequestStatus.completed, text=payload)


def _conversation_id(session: Any) -> str | None:
    """The conversation the session is in, once ChatGPT has given it one."""
    turn = getattr(session, "turn", None)
    conversation_id = getattr(turn, "conversation_id", None)
    return conversation_id if isinstance(conversation_id, str) and conversation_id else None


async def _set_title(session: Any, title: str, request: Any, budget: float) -> tuple[bool, str]:
    """Set the visible title of the conversation, through the page's own UI.

    `budget` is what is left of the operation the title belongs to: the
    rename runs inside a turn, and a budget of its own would overrun the
    turn it is part of. The budget is never made larger: a turn that has
    no time left gets no rename at all.

    The second value is what went wrong, for the caller that has to report
    it: a title that could not be set is a failure of this run, not
    something to try again silently.
    """
    left_over = float(budget)
    if left_over <= 0:
        # The turn is over: the rename is not started at all. A minimum
        # would give the title time the turn does not have.
        return False, "the turn had no time left for the title"
    try:
        ok = await session.set_title(title, timeout=min(TITLE_BUDGET, left_over))
    except AppError as exc:
        return False, exc.message
    except Exception as exc:  # pragma: no cover - the adapter's own failure
        return False, str(exc)
    if ok:
        return True, ""
    return False, f"the page did not show the title {title!r} after the rename"


def _title_budget(request: Any, opened: float | None = None) -> float:
    """The seconds a title operation may spend when nothing else bounds it.

    The caller's budget is the whole of it: what is LEFT of it is what a
    rename may spend. A rename that starts after the run has used the
    budget up does not get a fresh budget of its own -- and the seconds it
    would have got are the seconds the run had left.
    """
    budget = float(request.channel.timeout)
    if opened is not None:
        budget -= time.monotonic() - opened
    return max(0.0, min(TITLE_BUDGET, budget))


class _Title:
    """What the title of the conversation is doing.

    A title that was asked for is either there or it is a failure of the
    run: a chat the caller cannot find by name is not the chat it asked
    for (issue #71).
    """

    def __init__(self) -> None:
        self.titled = False
        self.error: str | None = None


def _title_on_first_id(
    session: Any,
    title: str,
    request: Any,
    state: _Title,
) -> None:
    """Set the title the moment the conversation gets its id.

    A new conversation has no id until ChatGPT has persisted its first
    turn, and that is the first moment it can be named. The turn's own
    latch says when that happened (issue #71), so the title is set there
    and not after the whole review: a review that fails later still leaves
    a named conversation behind.
    """
    turn = getattr(session, "turn", None)
    register = getattr(turn, "on_latch", None)
    if register is None:
        return

    async def fire(_convo_id: str, budget: float) -> None:
        ok, detail = await _set_title(session, title, request, budget)
        if ok:
            state.titled = True
        else:
            state.error = detail

    register(fire)


def _submission_state(outcome: CommandOutcome) -> Submitted:
    """What is known about the prompt: the outcome's own answer, or `yes`.

    A rename only happens on a conversation that EXISTS -- the title is
    set once the conversation has an id -- so the prompt did reach
    ChatGPT. The outcome's own answer is kept when it has one: a run that
    never sent its prompt must not claim it did because a title failed.
    """
    if outcome.error is not None and outcome.error.submitted is not None:
        return outcome.error.submitted
    return Submitted.yes


def _title_failure(outcome: CommandOutcome, detail: str, submitted: Submitted) -> CommandOutcome:
    """A title that did not stick: the review is reported, and so is the title.

    The submission state is the one the caller knows, not a fixed `yes`:
    a title failing does not change whether the prompt reached ChatGPT.
    """
    message = f"the chat title could not be set: {detail}"
    if outcome.error is not None:
        message = f"{outcome.error.message}; {message}"
    return CommandOutcome(
        status=RequestStatus.failed,
        text=outcome.text or "",
        error=ErrorInfo(kind=ErrorKind.error, message=message, submitted=submitted),
        conversation_id=outcome.conversation_id,
        request_id=outcome.request_id,
    )


def _with_exclusions(outcome: CommandOutcome, excluded: Sequence[str]) -> CommandOutcome:
    """A review that covered less than the tree does not claim to be complete.

    The excluded entries are named in the outcome, so a caller that reads
    the envelope sees the same omission the user was told about: a review
    that quietly skipped a part of the tree has not reviewed the tree
    (review R19).
    """
    if not excluded or outcome.status is not RequestStatus.completed:
        return outcome
    names = ", ".join(excluded)
    return CommandOutcome(
        status=RequestStatus.incomplete,
        text=outcome.text or "",
        error=ErrorInfo(
            kind=ErrorKind.incomplete,
            message=(
                f"the review did not cover {len(excluded)} entr(y/ies) of the working tree: {names}"
            ),
            submitted=Submitted.unknown,
        ),
    )


def _cleanup(
    workspaces: Sequence[ReviewWorkspace],
    keep: bool,
    say: Callable[[str], None],
    workspace: ReviewWorkspacePort,
) -> list[str]:
    """Remove the worktrees, on every exit path.

    A LIST, not one workspace: the preparation may finish AFTER this workflow
    was cancelled, and the worktree it produced has to be removed too (review
    P2.1).

    A worktree that could not be removed is a failure of the run, and it is
    returned as one: the outcome says so, and the caller does not report a
    clean run over a directory that is still on the disk.
    """
    failures: list[str] = []
    for ws in workspaces:
        if keep:
            _note(say, f"kept the review worktree at {ws.dir}")
            continue
        try:
            workspace.cleanup(ws)
        except Exception as exc:
            # The worktree is still on the disk. That is said out loud --
            # on stderr, so the payload of a dry run stays exactly the
            # payload -- and it reaches the outcome as a failure.
            failures.append(f"could not remove the review worktree at {ws.dir}: {exc}")
            # The note is a DIAGNOSTIC: a stderr that fails must not take the
            # failure with it, or the run reports a broken pipe instead of
            # the directory that is still on the disk (review, round
            # fourteen).
            _note(say, failures[-1])
    return failures


def _close_runner(runner: ToolRunner) -> list[str]:
    """Close the runner, and report what it could not stop.

    The close is tried a few times: a process that refused the first stop
    may be gone by the next one, and a close that gives up after a single
    attempt leaves a process behind.

    When every attempt fails, the runner is NOT forgotten: it still owns the
    processes it could not stop, and it is the only thing that can stop
    them. So it is handed to the owner of the leftovers, which keeps it and
    tries again. A process nobody owns is a process nobody will ever stop.

    The failures are RETURNED, not raised: the failure of a cleanup is a
    fact about the cleanup, and it never replaces the failure of the run.
    """
    failures: list[str] = []
    for attempt in range(CLOSE_ATTEMPTS):
        cleanup = Cleanup()
        cleanup.part(CLOSE_FAILURE, runner.close)
        if cleanup.ok:
            return []
        failures = cleanup.failures
        if attempt + 1 < CLOSE_ATTEMPTS:
            time.sleep(CLOSE_RETRY_DELAY)
    unclosed_executors().adopt(runner)
    return failures


def _note(say: Callable[[str], None], line: str) -> None:
    """A diagnostic, said if the stderr can take it.

    The stderr is not the outcome of a command: a closed pipe must not turn
    a run that did its work into a run that failed, and it must not hide the
    failure the run really has (review, round fourteen).
    """
    with suppress(Exception):
        say(line)


def _cleanup_failure(
    outcome: CommandOutcome, failures: Sequence[str], submitted: Submitted
) -> CommandOutcome:
    """The outcome of a run whose cleanup did not finish.

    The result of the run is kept -- the payload of a dry run is still the
    payload, byte for byte -- but the run is reported as failed: a clean
    preview is never claimed over a directory that is still on the disk, and
    a run that left a process running is never claimed as clean.

    A failure that came BEFORE the cleanup is KEPT: the message of the
    primary failure is the message, and what the cleanup could not do is
    added to it. A cleanup that failed does not get to replace the reason
    the run failed in the first place.
    """
    if not failures:
        return outcome
    message = "; ".join(failures)
    if outcome.error is not None:
        message = f"{outcome.error.message}; {message}"
    return CommandOutcome(
        status=RequestStatus.failed,
        result=outcome.result,
        error=ErrorInfo(
            kind=ErrorKind.error,
            message=message,
            submitted=submitted,
        ),
        conversation_id=outcome.conversation_id,
        request_id=outcome.request_id,
        text=outcome.text,
        stderr=message,
        extra=outcome.extra,
    )


def _readable_paths(ws: ReviewWorkspace) -> tuple[str, ...]:
    """The changed paths that are still there to be read.

    A DELETED file is part of the change and shows in the diff, but nothing
    is left of it to read — so asking for it would leave every review of such
    a change `incomplete` for a reason no tool call can fix.

    A SYMLINK is the same case: the file tools refuse to follow one and the
    search skips it, so no tool call can ever produce the evidence for it.
    """
    return tuple(
        path
        for path in ws.changed_paths
        if not (ws.dir / path).is_symlink() and (ws.dir / path).exists()
    )


def _review_task(base: str, merge_base: str, focus: str | None) -> str:
    """What the reviewer is asked to do (the Rust `review_task`, verbatim)."""
    task = (
        f"Code review. The change under review is everything from commit {merge_base} (where "
        f"this branch left {base}) to the current working tree, including new files. Start with "
        f"git_diff with rev={merge_base} and stat=true, then git_diff with rev={merge_base} "
        "(per path if it is long). Then read whatever else you need to judge the change for "
        "real — callers, definitions, related tests, strings of code the change builds — and "
        "choose for yourself what to read. Large files come in windows: use grep to find the "
        "lines you need and read_file with offset/limit around them. "
        "Look for real bugs: wrong logic, edge cases that break, error paths that leave state "
        "wrong, races, resource leaks, security problems. Do not modify any file, and do not "
        "run builds or test suites: passing tests are not a review, and the point is to find "
        "what they miss by reading the code. Before you answer, read the changed code itself, "
        "not only the diff.\n\n"
        "Answer in exactly this shape:\n"
        "FINDINGS — each verified issue, most severe first: file:line, what goes wrong, a "
        'concrete failure scenario, a suggested fix. Write "none" if you found none.\n'
        "EXAMINED — the files and functions you actually read to reach that verdict.\n"
        "NOT CHECKED — parts of the change you did not get to."
    )
    if focus and focus.strip():
        task += f"\n\nFocus: {focus}"
    return task


# -- ask --mode -------------------------------------------------------------


async def run_ask_mode(
    *,
    mode: DelegationMode,
    prompt: str,
    files: Sequence[Any],
    stdin_text: str | None,
    json_output: bool,
    channel_options: Any,
    channel_factory: ChannelFactory,
    say: Callable[[str], None],
) -> CommandOutcome:
    """`ask --mode plan|review|debug|research`: one packet, not an envelope.

    The context files were already read by the caller, so a path that does not
    read costs no page load.
    """
    del say
    context = _context_of(files, stdin_text)
    try:
        channel = channel_factory(channel_options)
    except Exception as exc:
        return CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
    try:
        async with channel.hold() as session:
            reply = await session.turn.run(
                delegation.build_prompt(mode, prompt, context), budget=None
            )
    except Exception as exc:
        return CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
    try:
        packet = delegation.parse_packet(reply)
    except ValueError as exc:
        return CommandOutcome(
            status=RequestStatus.unparseable,
            error=ErrorInfo(
                kind=ErrorKind.unparseable, message=str(exc), submitted=Submitted.unknown
            ),
        )
    if json_output:
        return CommandOutcome(
            status=RequestStatus.completed,
            result=packet.model_dump(mode="json"),
            text=delegation.render_packet_json(packet),
        )
    return CommandOutcome(status=RequestStatus.completed, text=_packet_summary(packet))


def _context_of(files: Sequence[Any], stdin_text: str | None) -> str:
    """The `--file` and stdin context, in the reference's one block."""
    parts: list[str] = []
    for file in files:
        parts.append(f"### File: {file.path}\n{_fenced(file.text)}\n")
    if stdin_text:
        parts.append(f"### stdin\n{_fenced(stdin_text)}\n")
    return "\n".join(parts)


def _fenced(text: str) -> str:
    """Wrap the text in a fence long enough to hold its own backticks."""
    longest = 0
    for run in text.split("`")[:-1]:
        longest = max(longest, len(run.split("```")[-1]) + 3)
    fence = "`" * max(3, longest)
    return f"{fence}\n{text}\n{fence}"


def _packet_summary(packet: DelegationPacket) -> str:
    """The human-readable packet the reference prints without `--json`."""
    out = [f"Goal: {packet.goal}", f"Verdict: {packet.verdict.value}"]
    for title, lines in (
        ("Summary", packet.summary),
        ("Risks", packet.risks),
        ("Tests", packet.tests),
        ("Acceptance", packet.acceptance),
        ("Do NOT do", packet.do_not_do),
    ):
        if lines:
            out.append("")
            out.append(f"{title}:")
            out.extend(f"  - {line}" for line in lines)
    if packet.plan:
        out.append("")
        out.append("Plan:")
        for step in packet.plan:
            out.append(f"  {step.step}. [{step.target}] {step.action}")
            out.append(f"     Success: {step.success_criteria}")
    return "\n".join(out)


# -- work -------------------------------------------------------------------

#: The sentinel ChatGPT must append so `--loop` can tell whether it is done.
STATUS_LINE = (
    "End your reply with a line that is exactly `STATUS: DONE` if the task is fully "
    "complete, or `STATUS: CONTINUE` if more tool steps remain."
)

#: Why there is NO automatic re-nudge, though one used to live here.
#:
#: `work` drives ChatGPT through the browser, and the model calls the local tools
#: through the remote MCP connector. The only thing this side sees is the final
#: text. A short, hedging or evidence-free reply does NOT prove that no tool ran:
#: the model may have modified files, committed, built, or deployed and then
#: written a bad summary. The old code judged the text with heuristics that
#: are gone now, and re-sent the task — which turned "the summary was thin"
#: into "do it again".
#:
#: Issue #62 is explicit: a thin reply alone must never trigger a resend; a
#: retry needs positive, request-correlated evidence that NOTHING executed; and
#: unknown state is reported as incomplete rather than retried. The connector
#: exposes no such evidence (`work` is the `experimental` class precisely
#: because of that), so there is no case in which this code may resend.
#:
#: The flags are kept for compatibility (`--retries` is still accepted and
#: still defaulted); it now only says how thin a report has to be before the
#: result is reported as `incomplete` instead of `completed`.

#: A HEDGE — a phrase that means the model described the work instead of
#: doing it — is a CLAIM, and a claim is not evidence (reviews P1, R20). The
#: list of such phrases is gone with the heuristics that used it: nothing
#: reads them, and a reader would assume they decide something.
#:
#: An earlier version treated these strings as proof that a tool had run: a
#: reply containing "```", "$ " or "diff --git" was called substantiated. It is
#: not. The model writes its own reply, so it can print "$ pytest — 120 passed"
#: without calling anything.
#:
#: The next attempt counted lines in the tool server's ledger, and that was
#: wrong for a different reason: the count is GLOBAL to the server, not tied to
#: this request. A concurrent client's `bash` raised it while this task called
#: nothing, and a rejected call (bad arguments, refused by the executor) raised
#: it without doing any work. It could therefore neither confirm nor refute
#: anything, and it was never wired in production — the honest reading of that
#: experiment is that it could not be made correct, so it is GONE rather than
#: connected.
#:
#: What remains is true by construction: the only evidence this side can have
#: about a tool call is one correlated with THIS request, and the connector does
#: not provide one (#62). So text is never evidence, and `work` reports
#: `incomplete` whenever it cannot confirm the state.


def _unconfirmable(say: Callable[[str], None]) -> bool:
    """Is this turn's execution state unknown? Always `True`, and that is the point.

    `work` sees only the model's final text. Whether the connector ran a tool is
    decided on the far side, and no request-correlated record of it comes back
    (issue #62). A reply that claims results, a reply that stays silent and a
    reply that hedges are all indistinguishable from this side, so the honest
    answer is always "cannot confirm" — never "done".

    Deliberately not a heuristic: a heuristic means guessing which texts to
    trust, and the two review rounds that tried it found the guess wrong in both
    directions — a confident fake passed, and a real one-line result failed.
    """
    _note(
        say,
        "work: the connector returns no request-correlated record of tool "
        "execution, so this run cannot confirm that anything ran; reporting "
        "incomplete (issue #62)",
    )
    return True


async def run_work(
    request: Any,
    *,
    channel_factory: ChannelFactory,
    say: Callable[[str], None],
) -> CommandOutcome:
    """The connector-driven closed loop.

    Experimental by contract: the connector's freshness and Instant-level tool
    calling are both flaky, and this workflow preserves the observable
    behaviour rather than promising reliability. The `chatgpt-use` app is
    @-mentioned into every message, because a custom app's tools are only
    offered to a message that mentions it.
    """
    try:
        channel = channel_factory(request.channel)
    except Exception as exc:
        return CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
    try:
        async with channel.hold() as session:
            text, reached_limit = await _drive_work(
                session,
                request.task,
                request.loop,
                request.max_turns,
                say,
            )
    except Exception as exc:
        return CommandOutcome(status=RequestStatus.failed, error=_error_from_exc(exc))
    if reached_limit:
        # The loop ran out of turns before ChatGPT said it was done. Reporting
        # `completed` here would claim an unfinished task, so this is the
        # contract's `incomplete` — the same status a turn that never settled
        # gets. The transcript still carries what was done.
        return CommandOutcome(status=RequestStatus.incomplete, text=text)
    return CommandOutcome(status=RequestStatus.completed, text=text)


async def _drive_work(
    session: Any,
    task: str,
    loop: bool,
    max_turns: int,
    say: Callable[[str], None],
) -> tuple[str, bool]:
    """The transcript, and whether the execution state is unconfirmed.

    The second value is `True` unless the loop saw an unambiguous
    `STATUS: DONE`, and even that is only the model's claim — see
    `_unconfirmable`. The caller reports `incomplete` on `True`.
    """
    prompt = (
        f"TASK: {task}\n\n"
        "Carry out the TASK above RIGHT NOW on the local project using your connected "
        "`chatgpt-use` tools — call them directly: read_file / list_dir / grep / git_status / "
        "git_diff / git_log / git_show / git_blame / write_file / edit_file / bash (run "
        "builds/tests and read the real output). Do NOT ask for clarification or for files, "
        "and do NOT just describe what you would do — actually call the tools and do it. The "
        "task is fully specified above; if any detail is ambiguous, make a reasonable choice "
        "and proceed. When finished, reply with a concise report: the exact commands you ran, "
        "their key output, and the final result/status."
    )
    if loop:
        prompt += "\n\n" + STATUS_LINE

    reply = await _send_once(session, prompt)
    transcript = reply
    unconfirmed = _unconfirmable(say)
    if not loop:
        # Not a reason to send the task again, and a reason not to call the run
        # complete: the caller reports `incomplete`.
        return transcript, unconfirmed

    # `--loop` still drives extra turns: that is useful, and refusing to
    # continue would make the flag a lie. What it may never do is CONCLUDE.
    # `STATUS: DONE` is the model's claim and nothing here can check it, so the
    # loop keeps working until the model says DONE or the turn budget runs out,
    # and the result is `incomplete` either way (issue #62).
    turn = 1
    limit = max(1, max_turns)
    while not _status_is_done(reply) and turn < limit:
        turn += 1
        _note(say, f"loop: turn {turn}/{max_turns} — sending continue")
        cont = (
            "Continue the TASK — keep calling your `chatgpt-use` tools to make real progress, "
            "do not repeat already-finished steps, and report what you did this turn. "
            f"{STATUS_LINE}"
        )
        reply = await _send_once(session, cont)
        transcript += "\n\n---\n\n" + reply

    _note(
        say,
        f"loop: stopping after {turn} turn(s); no state this side can confirm, because "
        "the connector returns no request-correlated record of tool execution (#62)",
    )
    return transcript, True


async def _send_once(session: Any, message: str) -> str:
    """Send ONE message and return the reply. No judging, no re-sending.

    It does not re-send, and that is the fix rather than an omission. The tool
    calls run on the far side of the connector, so a bad SUMMARY says nothing
    about whether the task happened. Re-sending on that guess is how a "finish
    the refactor" turns into a second refactor — see #62.

    There is no retry count here either, and none in the application API: the
    number controlled nothing, and a parameter a caller can set but that
    changes no behaviour is worse than no parameter at all (review P2.1). The
    CLI still ACCEPTS `--retries` so existing scripts keep working; it says it
    is deprecated and ignores it.
    """
    return await session.turn.run(message, budget=None)


def _status_is_done(reply: str) -> bool:
    """Does the reply END with exactly one, unambiguous `STATUS: DONE`?

    The old check was `any(... for line in reply.splitlines()[-4:])`, which
    said "done" to a reply that carried `STATUS: DONE` and then `STATUS:
    CONTINUE` — the contradictory pair — because one of them matched. `--loop`
    then stopped with work outstanding and reported it complete.

    The rules now: every line that declares a status is collected (a malformed
    `STATUS: maybe` counts as a declaration it cannot read); there must be
    exactly one; and it must be the LAST non-empty line, so a stale marker
    followed by more work is not an answer. Anything else is "not done", which
    makes the loop continue or the run report `incomplete` — the safe side,
    because a wrong "done" is a task the user believes finished.
    """
    declared: list[str] = []
    for line in reply.splitlines():
        text = line.strip()
        if not text.lower().startswith("status:"):
            continue
        value = text.split(":", 1)[1].strip().lower()
        declared.append(value)
    if len(declared) != 1:
        return False
    if declared[0] != "done":
        return False
    # …and it has to be the last thing said: a marker followed by more prose is
    # not a final status.
    tail = [line for line in reply.splitlines() if line.strip()]
    return bool(tail) and tail[-1].strip().lower().startswith("status:")


# -- handoff ----------------------------------------------------------------


async def run_handoff(
    request: Any, *, runner: ProcessRunner, say: Callable[[str], None]
) -> CommandOutcome:
    """Assemble the executor instruction, and run it when `--execute`."""
    raw = sys.stdin.read() if request.packet == "-" else None
    if raw is None:
        try:
            raw = Path(request.packet).read_text(encoding="utf-8")
        except Exception as exc:
            return CommandOutcome(
                status=RequestStatus.failed,
                error=ErrorInfo(
                    kind=ErrorKind.error,
                    message=(f"failed to read delegation packet from '{request.packet}': {exc}"),
                ),
            )
    try:
        packet = delegation.parse_packet(raw)
        _check_verdict(packet)
    except ValueError as exc:
        return CommandOutcome(
            status=RequestStatus.failed,
            error=ErrorInfo(kind=ErrorKind.error, message=str(exc)),
        )

    instruction = delegation.render_instruction(packet)
    cwd = Path(request.cwd) if request.cwd is not None else Path.cwd()
    executor_name = "Codex" if request.to is Executor.codex else "Claude Code"

    if not request.execute:
        return CommandOutcome(
            status=RequestStatus.completed,
            text=(
                "=== DRY-RUN: executor handoff (pass --execute to actually run) ===\n"
                f"Executor  : {executor_name}\n"
                f"Directory : {cwd}\n"
                f"Command   : {_command_line(request.to, instruction)}\n\n"
                "--- instruction that would be sent ---\n"
                f"{instruction}\n"
                "--- end instruction ---"
            ),
        )

    _note(say, f"=== HANDOFF: executing via {executor_name} ===")
    _note(say, f"Working directory: {cwd}")
    _note(say, "--- instruction ---")
    _note(say, instruction)
    _note(say, "--- end instruction ---")
    import anyio

    # The flag this call passes to the runner. A cancelled request must stop
    # `codex exec`, not wait out its two-hour deadline — and a cancellation
    # that only stopped the await would leave the child running with nobody
    # reading it, which is the same defect the tool executor had.
    cancelled = threading.Event()

    try:
        # OFF THE EVENT LOOP: `runner.run` blocks until `codex exec` or
        # `claude -p` finishes — minutes, or the two-hour deadline — so calling
        # it here would freeze every other task, including the cancel watcher
        # that has to stop this very child.
        #
        # `abandon_on_cancel=True` so the cancellation reaches THIS frame at
        # once. With the wait held (the default), the flag below would be set
        # only after the child had already finished — the defect the tool
        # executor had, in the same shape.
        outcome = await anyio.to_thread.run_sync(
            lambda: runner.run(
                _executor_argv(request.to, instruction), cwd=cwd, cancelled=cancelled
            ),
            abandon_on_cancel=True,
        )
    except BaseException as exc:
        # Cancelled, or the runner raised. Setting the flag is what turns "stop
        # waiting" into "stop the child": the runner polls it, kills the process
        # group and reaps it. A `CancelledError` is a BaseException, so it is
        # caught here and re-raised rather than turned into a failed outcome.
        cancelled.set()
        if isinstance(exc, Exception):
            return CommandOutcome(
                status=RequestStatus.failed,
                error=ErrorInfo(
                    kind=ErrorKind.error, message=f"failed to run {executor_name}: {exc}"
                ),
            )
        raise
    if outcome.missing:
        return CommandOutcome(
            status=RequestStatus.failed,
            error=ErrorInfo(kind=ErrorKind.error, message=f"failed to spawn {executor_name}"),
        )

    # The agent's own words. `codex exec` and `claude -p` report the RESULT on
    # stdout — the diff, the summary, the files touched — so dropping it left
    # the caller with a success line and nothing the executor actually said,
    # and with an exit code and no stderr when it failed.
    report = outcome.stdout.strip() or outcome.stderr.strip()
    # `partial`, not `truncated`: the report is a prefix whether the cap cut it
    # or the pipe was held open, and either way handing it back as the whole of
    # what the executor said is a lie the caller cannot detect.
    if outcome.partial:
        report += (
            "\n\n[PARTIAL: the output was cut short, so this is the beginning "
            "of what the executor printed.]"
        )

    if outcome.end != "exited":
        # Killed by us, not by the agent: its exit status is ours, so reporting
        # it as "exited with status N" would be a lie about what happened.
        why = {
            "timed_out": "hit its deadline and was stopped",
            "cancelled": "was cancelled",
            "capped": "was stopped at the output limit",
            "pipe_held": "exited, but left a child holding its output open",
        }.get(outcome.end, f"ended as {outcome.end}")
        return CommandOutcome(
            status=RequestStatus.failed,
            error=ErrorInfo(
                kind=ErrorKind.error,
                message=f"{executor_name} {why}." + (f"\n\n{report}" if report else ""),
            ),
        )

    if outcome.returncode != 0:
        return CommandOutcome(
            status=RequestStatus.failed,
            error=ErrorInfo(
                kind=ErrorKind.error,
                message=(
                    f"{executor_name} exited with status {outcome.returncode}; "
                    "the task is NOT confirmed done."
                    + (f"\n\n{report}" if report else "\n\n(it printed nothing)")
                ),
            ),
        )

    # Exit 0 is not the same claim as "the task is done": the process stopped
    # cleanly, and that is all this command can honestly say. The report is what
    # the caller reads to judge the work.
    return CommandOutcome(
        status=RequestStatus.completed,
        text=(
            f"{executor_name} exited successfully (status 0). Its report:\n\n"
            + (report if report else "(it printed nothing)")
        ),
    )


def _check_verdict(packet: DelegationPacket) -> None:
    """A plan that is not `proceed` is not executed."""
    if packet.verdict is DelegationVerdict.proceed:
        return
    if packet.verdict is DelegationVerdict.revise:
        risks = ", ".join(packet.risks) if packet.risks else "(no risks listed)"
        raise ValueError(
            "plan verdict is REVISE — another planning pass is needed before execution.\n"
            f"Risks surfaced: {risks}"
        )
    blockers = ", ".join(packet.risks) if packet.risks else "(no blockers listed)"
    raise ValueError(f"plan verdict is BLOCKED — execution refused.\nBlockers: {blockers}")


def _executor_argv(executor: Executor, instruction: str) -> list[str]:
    if executor is Executor.codex:
        return ["codex", "exec", instruction]
    if executor is Executor.claude_code:
        return ["claude", "-p", instruction]
    raise ValueError(f"unknown executor: {executor!r}")


def _command_line(executor: Executor, instruction: str) -> str:
    argv = _executor_argv(executor, instruction)
    return " ".join(repr(part) if " " in part else part for part in argv)


# -- shared -----------------------------------------------------------------


def _threaded(executor: ToolRunner) -> Any:
    """Run a blocking tool call off the event loop.

    The executor is synchronous by design (it is the adapter's own little
    surface), and every tool it runs is blocking: file I/O, a recursive grep,
    a `git` or shell subprocess. Awaiting it on the loop would stall
    cancellation and every other task for the duration of a build.

    `anyio` is already a runtime dependency of the package, and the composition
    root already runs the whole command under it, so this needs no new one.
    """

    cancel = getattr(executor, "cancelled", None)

    async def execute(name: str, arguments: dict[str, Any], call_id: str) -> Any:
        import anyio

        try:
            return await anyio.to_thread.run_sync(
                lambda: executor.execute(name, arguments, call_id=call_id),
                # Abandon the WAIT but not the work: the cancel has to reach
                # this frame now, so the flag below can be set now.
                #
                # `abandon_on_cancel=False` looks safer and is the opposite: it
                # makes anyio hold the cancellation until the thread finishes,
                # so the flag was set only after the command it was meant to
                # stop had already run to completion (measured: a 30-second
                # `sleep` kept running, and the flag flipped at second 30).
                abandon_on_cancel=True,
            )
        except BaseException:
            # The workflow was cancelled (or failed) while a tool ran. The
            # executor's own flag is what the shell polls, so setting it here is
            # what turns "stop waiting" into "stop the command". The abandoned
            # thread keeps running just long enough to see the flag and kill its
            # child, then exits; its return value is dropped, which is correct
            # for a call nobody is waiting for any more.
            if cancel is not None:
                cancel.set()
            raise

    return execute


def _sender(session: Any) -> Send:
    """The agent loop's `send`: one turn, in the session the workflow holds."""

    async def send(message: str) -> str:
        return await session.turn.run(message, budget=None)

    return send


def _error_from_exc(exc: Exception) -> ErrorInfo:
    if isinstance(exc, AppError):
        return ErrorInfo(kind=exc.kind, message=exc.message, submitted=exc.submitted)
    return ErrorInfo(kind=ErrorKind.error, message=str(exc))
