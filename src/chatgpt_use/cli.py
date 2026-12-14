"""The Typer CLI: the command surface of the frozen contract.

Every command, option, default and accepted value is transcribed from
`docs/contract/contract.json` → `cli`. The help *wording* is the same too,
where the contract carries it; the layout is Typer's, and the contract says
the layout is not normative.

The handlers only parse and dispatch: they build a typed request and call the
application layer. They own no browser, no filesystem and no server.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import typer

from . import __version__
from .application.requests import (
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
    SkillsDir,
    StatusRequest,
    UpgradeRequest,
    WorkRequest,
    validate_chat_title,
)
from .application.use_cases import PendingPortError
from .composition import Runtime, build_runtime
from .domain.defaults import (
    DEFAULT_BUSY,
    DEFAULT_CONNECTOR,
    DEFAULT_HOST,
    DEFAULT_PROFILE,
    DEFAULT_PROJECT,
    DEFAULT_TIMEOUT,
    MCP_BASH_TIMEOUT,
    MCP_PORT,
    REVIEW_BASE,
    REVIEW_MAX_STEPS,
    RUN_MAX_STEPS,
    SERVE_PORT,
    WORK_MAX_TURNS,
    WORK_RETRIES,
)
from .domain.enums import (
    AuthMode,
    BusyPolicy,
    CleanupScope,
    DelegationMode,
    Executor,
    McpProfile,
    PermissionMode,
)
from .domain.models import CommandOutcome, valid_request_id
from .infrastructure.lifecycle import coordinator

__all__ = ["app", "main"]

ABOUT = "Drive your ChatGPT web subscription as a coding-agent backend (no API key)."

PROFILE_HELP = 'Which Chrome profile to drive: auto (default) | relay | "Profile 3"'
SESSION_HELP = (
    'chrome-use session name. Defaults to the shared "chatgpt-web" session so every run '
    "reuses ONE ChatGPT window; override only to get a separate tab"
)
PROJECT_HELP = "File the conversation under a ChatGPT Project (empty = plain chat)"
TIMEOUT_HELP = "Total wall-clock budget per model turn, in seconds"
MODEL_HELP = (
    'Select the composer "Intelligence" level: instant | medium | high | "extra high" | pro '
    "(or a raw menu label). GPT-5.5 Pro can only be reached here (it has no Apps/MCP). "
    "`current` leaves the picker alone and uses the account's current model. Default: the "
    "account's current level (`work` defaults to instant)"
)
BUSY_HELP = (
    "When another run is using the ChatGPT window: wait for it, or fail at once "
    '(error kind "busy") without touching the browser'
)
CLOSE_TAB_HELP = (
    "Close the tab this run opened when the work is done, to bound Chrome's memory. The run "
    "drives a chrome-use session of its own, so the tab is provably ours; cannot be "
    "combined with --session, whose tab may be shared with another process"
)

app = typer.Typer(
    name="chatgpt-use",
    help=ABOUT,
    add_completion=False,
    no_args_is_help=True,
)


def _show_version(value: bool) -> None:
    """Print the version and leave: the flag is eager, so it works without a
    command."""
    if value:
        typer.echo(f"chatgpt-use {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "-V",
        "--version",
        help="Print version",
        is_eager=True,
        callback=_show_version,
    ),
) -> None:
    """Drive your ChatGPT web subscription as a coding-agent backend (no API key)."""


def _dispatch(runtime: Runtime, request: CommandRequest, *, exact_stdout: bool = False) -> None:
    """Hand the request to the application layer and report what came back.

    The dispatch is where this process owns SIGTERM (#36): a signal cancels
    the run so the child it started is stopped and reaped, and only then does
    the shutdown run — the previous handler if the host installed one, the
    default disposition otherwise.
    """
    try:
        outcome = asyncio.run(_execute(runtime, request))
    except PendingPortError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    _report(outcome, exact_stdout=exact_stdout)
    raise typer.Exit(code=outcome.exit_code)


def _report(outcome: CommandOutcome, *, exact_stdout: bool = False) -> None:
    """Print what a command produced: its text, or its one JSON envelope.

    A diagnostic that belongs on stderr is written there and never mixed into
    the envelope: `status` reports a missing receipt with `error: …` and exit
    1, while `--json` and `--output-schema` stay contract-clean on stdout.

    `exact_stdout` prints the text with no trailing newline: the dry run of a
    review hands the caller a payload to redirect into a file, and an extra
    newline would be a byte the reviewer never sent.
    """
    if outcome.stderr is not None:
        typer.echo(outcome.stderr, err=True)
    if outcome.text is not None:
        typer.echo(outcome.text, nl=not exact_stdout)
    elif outcome.stderr is None:
        # `contract.json` → `envelopes.notes`: a failure of `status` is reported
        # on stderr with exit 1, and nothing goes to stdout. Every other
        # command prints its one envelope.
        typer.echo(json.dumps(outcome.to_json(), ensure_ascii=False))


async def _execute(runtime: Runtime, request: CommandRequest) -> CommandOutcome:
    """Run the request under the lifecycle owner.

    Async because the hold ends only after the abandoned cleanups are done:
    giving the disposition back — and closing the loop — earlier would let the
    parent exit over a child that is still being created (#36, #38).
    """
    async with coordinator.running():
        return await runtime.execute(request)


def _channel(
    profile: str,
    session: str | None,
    project: str,
    timeout: int,
    model: str | None,
    busy: BusyPolicy,
    close_tab: bool = False,
    cleanup: CleanupScope = CleanupScope.request,
) -> ChannelOptions:
    return ChannelOptions(
        profile=profile,
        session=session,
        project=project,
        timeout=timeout,
        model=model,
        busy=busy,
        session_named=session is not None,
        cleanup=cleanup if close_tab else CleanupScope.off,
    )


def _skills_dir(raw: str | None) -> SkillsDir:
    """`--skills-dir` has three states: absent (the default root), empty
    (discovery disabled) and a path (that root)."""
    if raw is None:
        return SkillsDir()
    if raw == "":
        return SkillsDir(disabled=True)
    return SkillsDir(path=Path(raw))


def _check_request_id(value: str) -> str:
    """`contract.json` → `receipts.id_rules`: the id becomes a file name."""
    if valid_request_id(value):
        return value
    typer.echo(
        f"error: invalid request id {value!r}: use letters, digits, '.', '_' or '-' (up to 128)",
        err=True,
    )
    raise typer.Exit(code=1)


def _request_id(value: str | None) -> str | None:
    """The optional form: `--request-id` may be left out."""
    return None if value is None else _check_request_id(value)


def _conversation_name(value: str | None) -> str | None:
    """Validate `--conversation` the same way request ids are validated.

    The name becomes a file name under ~/.chatgpt-use/conversations/, so it has
    to stay conservative.
    """
    if value is None:
        return None
    try:
        from .domain.models import validate_conversation_name as validate

        validate(value)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    return value


def _chat_title(value: str | None) -> str | None:
    """Validate `--chat-title` the same way `--conversation` is validated.

    An empty title is not a title: it would be read as "no title was asked
    for", and the run would quietly do something else than what was asked.
    """
    if value is None:
        return None
    try:
        validate_chat_title(value)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    return value


@app.command("ask")
def ask(
    prompt: str = typer.Argument(..., help="The question / instruction to send to ChatGPT"),
    files: list[str] = typer.Option(
        [],
        "--file",
        help="Files whose contents are prepended as context (repeatable)",
        metavar="FILES",
    ),
    images: list[str] = typer.Option(
        [],
        "--image",
        help=(
            "Images uploaded to the message as attachments, so ChatGPT can see them "
            "(repeatable; png, jpg, jpeg, gif or webp). Plain ask mode only"
        ),
        metavar="IMAGES",
    ),
    mode: DelegationMode = typer.Option(
        DelegationMode.ask,
        "--mode",
        help=(
            "Delegation mode: ask (plain text) | plan | review | debug | research. "
            "Non-ask modes send a typed delegation packet and parse a structured reply"
        ),
        metavar="MODE",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help=(
            "Print ONE JSON envelope on stdout instead of text, with an exit code to match: "
            "{status, result: {text}, conversation_id, request_id, error}. Same statuses and "
            "codes as --output-schema. For --mode plan|review|... it prints the parsed "
            "delegation packet instead"
        ),
        metavar="JSON",
    ),
    stdin: bool = typer.Option(
        False,
        "--stdin",
        help=(
            "Read stdin as context, waiting for it to close. By default stdin is read only "
            "when it is not a terminal and data arrives within a few seconds"
        ),
        metavar="STDIN",
    ),
    no_stdin: bool = typer.Option(
        False,
        "--no-stdin",
        help="Never read stdin",
        metavar="NO_STDIN",
    ),
    output_schema: Path | None = typer.Option(
        None,
        "--output-schema",
        help=(
            "Ask for one JSON value, validate it against this JSON Schema file and print ONE "
            "result envelope on stdout: status completed | schema_violation | unparseable | "
            "incomplete | unavailable | failed | schema_error, with a matching exit code. "
            "Plain ask mode only; implies JSON output"
        ),
        metavar="FILE",
    ),
    request_id: str | None = typer.Option(
        None,
        "--request-id",
        help=(
            "Caller-chosen id for this request (letters, digits, . _ -; up to 128). A receipt "
            "at ~/.chatgpt-use/requests/<id>.json records it from before submission to the end "
            "of the turn; `chatgpt-use status <id>` reads it. An id whose request may have "
            "reached ChatGPT is never sent again"
        ),
        metavar="ID",
    ),
    conversation: str | None = typer.Option(
        None,
        "--conversation",
        help=(
            "Name of a persistent ChatGPT conversation. On first use a new conversation is "
            "created and its id is stored under ~/.chatgpt-use/conversations/; later uses with "
            "the same name reopen that conversation, including after CLI restarts. Different "
            "names are independent. Omit it to keep the current one-shot behavior"
        ),
        metavar="NAME",
    ),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
    close_tab: bool = typer.Option(False, "--close-tab", help=CLOSE_TAB_HELP, metavar="CLOSE_TAB"),
) -> None:
    """Mode 1 · sidekick — one-shot question with optional file context, no tools"""
    _dispatch(
        build_runtime(),
        AskRequest(
            prompt=prompt,
            files=tuple(files),
            images=tuple(images),
            mode=mode,
            json_output=json_output,
            stdin=stdin,
            no_stdin=no_stdin,
            output_schema=output_schema,
            request_id=_request_id(request_id),
            conversation=_conversation_name(conversation),
            channel=_channel(profile, session, project, timeout, model, busy, close_tab),
        ),
    )


@app.command("run")
def run(
    task: str = typer.Argument(
        ..., help="The task for ChatGPT to accomplish by calling local tools"
    ),
    cwd: Path | None = typer.Option(
        None, "--cwd", help="Working directory the tools operate in (default: current dir)"
    ),
    approve: bool = typer.Option(
        False,
        "--approve",
        help="Require interactive approval before each side-effecting tool call",
        metavar="APPROVE",
    ),
    max_steps: int = typer.Option(
        RUN_MAX_STEPS, "--max-steps", help="Hard cap on agent-loop iterations", metavar="MAX_STEPS"
    ),
    permission_mode: PermissionMode = typer.Option(
        PermissionMode.trusted,
        "--permission-mode",
        help=(
            "Command-gating level for `bash` (safe|trusted|dangerous). "
            "Local Mode-2 defaults to trusted"
        ),
        metavar="PERMISSION_MODE",
    ),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
    close_tab: bool = typer.Option(False, "--close-tab", help=CLOSE_TAB_HELP, metavar="CLOSE_TAB"),
) -> None:
    """Mode 2 · brain — ChatGPT drives local tools in an agent loop until done"""
    _dispatch(
        build_runtime(),
        RunRequest(
            task=task,
            cwd=cwd,
            approve=approve,
            max_steps=max_steps,
            permission_mode=permission_mode,
            channel=_channel(profile, session, project, timeout, model, busy, close_tab),
        ),
    )


@app.command("review")
def review(
    base: str = typer.Option(
        REVIEW_BASE,
        "--base",
        help=(
            "Review the change since this ref's merge-base with HEAD. Uncommitted and "
            "untracked work is included"
        ),
        metavar="BASE",
    ),
    focus: str | None = typer.Option(
        None, "--focus", help="Extra direction for the reviewer (what to focus on)"
    ),
    max_steps: int = typer.Option(
        REVIEW_MAX_STEPS,
        "--max-steps",
        help="Hard cap on tool rounds (each is one ChatGPT message)",
        metavar="MAX_STEPS",
    ),
    keep: bool = typer.Option(
        False,
        "--keep",
        help="Leave the review worktree in place afterwards (its path is printed)",
        metavar="KEEP",
    ),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    conversation: str | None = typer.Option(
        None,
        "--conversation",
        help=(
            "Name of a persistent ChatGPT conversation. The first run creates one and "
            "stores its id under ~/.chatgpt-use/conversations/; later runs with the "
            "same name reopen that conversation. Omit it for a one-shot review"
        ),
        metavar="NAME",
    ),
    chat_title: str | None = typer.Option(
        None,
        "--chat-title",
        help=(
            "Visible title of the ChatGPT conversation, set through the page's own UI "
            "(for example '#3373'). Distinct from --conversation, which is the local "
            "name of the conversation"
        ),
        metavar="TITLE",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "Print the exact first message the review would send, and nothing else: "
            "no browser, no chat, no tool runs"
        ),
        metavar="DRY_RUN",
    ),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
    close_tab: bool = typer.Option(False, "--close-tab", help=CLOSE_TAB_HELP, metavar="CLOSE_TAB"),
) -> None:
    """Code review by ChatGPT that explores the repository itself: starting from the
    change against --base, it reads whatever code it needs (read-only tools, in a
    throwaway worktree) and reports verified bugs"""
    _dispatch(
        build_runtime(),
        ReviewRequest(
            base=base,
            focus=focus,
            max_steps=max_steps,
            keep=keep,
            conversation=_conversation_name(conversation),
            chat_title=_chat_title(chat_title),
            dry_run=dry_run,
            channel=_channel(profile, session, project, timeout, model, busy, close_tab),
        ),
        exact_stdout=dry_run,
    )


@app.command("serve")
def serve(
    port: int = typer.Option(
        SERVE_PORT,
        "--port",
        help="Port for the local Anthropic-compatible endpoint",
        metavar="PORT",
    ),
    host: str = typer.Option(DEFAULT_HOST, "--host", help="Bind host", metavar="HOST"),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
    close_tab: bool = typer.Option(False, "--close-tab", help=CLOSE_TAB_HELP, metavar="CLOSE_TAB"),
    token: str | None = typer.Option(
        None,
        "--token",
        envvar="CHATGPT_USE_SERVE_TOKEN",
        help=(
            "Shared secret callers must present as a Bearer token. Required when "
            "--host is not loopback; without it the endpoint refuses to bind beyond "
            "this machine. Also read from CHATGPT_USE_SERVE_TOKEN, so the secret does "
            "not have to sit in the process list."
        ),
        metavar="TOKEN",
    ),
) -> None:
    """Mode 3 · drop-in — Anthropic-compatible /v1/messages shim for Claude Code"""
    _dispatch(
        build_runtime(),
        ServeRequest(
            port=port,
            host=host,
            token=token,
            channel=_channel(
                profile, session, project, timeout, model, busy, close_tab, CleanupScope.shutdown
            ),
        ),
    )


@app.command("mcp")
def mcp(
    port: int = typer.Option(
        MCP_PORT,
        "--port",
        help="Port for the local MCP server (expose via a public tunnel for ChatGPT)",
        metavar="PORT",
    ),
    host: str = typer.Option(DEFAULT_HOST, "--host", help="Bind host", metavar="HOST"),
    cwd: Path | None = typer.Option(
        None,
        "--cwd",
        help="Root directory the exposed tools operate in (default: current dir)",
    ),
    token: str | None = typer.Option(
        None,
        "--token",
        help="Shared secret required to call the server (recommended when tunneled)",
        metavar="TOKEN",
    ),
    profile: McpProfile = typer.Option(
        McpProfile.read_only,
        "--profile",
        help=(
            "Which tools to expose: read-only (read_file/list_dir/grep — DEFAULT, safe for a "
            "public tunnel) or full (also write_file/bash — only on a trusted, non-exposed setup)"
        ),
        metavar="PROFILE",
    ),
    permission_mode: PermissionMode = typer.Option(
        PermissionMode.safe,
        "--permission-mode",
        help="Command-gating level for `bash` under --profile full (safe|trusted|dangerous)",
        metavar="PERMISSION_MODE",
    ),
    auth_mode: AuthMode = typer.Option(
        AuthMode.token,
        "--auth-mode",
        help=(
            "Authentication mode: token (default shared-secret Bearer) or oauth "
            "(OAuth 2.1 + PKCE; the shared secret unlocks the authorization form)"
        ),
        metavar="AUTH_MODE",
    ),
    bash_timeout: int = typer.Option(
        MCP_BASH_TIMEOUT,
        "--bash-timeout",
        help=(
            "Per-command timeout (seconds) for the persistent `bash` terminal under --profile "
            "full; 0 = unlimited. Bounds a hung command so it can't freeze the "
            "single-threaded server. The shell keeps cwd + exported env across calls"
        ),
        metavar="BASH_TIMEOUT",
    ),
    skills_dir: str | None = typer.Option(
        None,
        "--skills-dir",
        help=(
            "Directory to expose to the `list_skills`/`read_skill` tools (lets ChatGPT discover "
            "+ follow local agent skills, then run them via bash). Defaults to "
            "`~/.claude/skills`. Pass an empty string to DISABLE skill discovery"
        ),
        metavar="SKILLS_DIR",
    ),
) -> None:
    """MCP channel — local MCP server exposing project tools to a regular GPT-5.5
    (native tool-calling; reach it from ChatGPT via a public tunnel)"""
    _dispatch(
        build_runtime(),
        McpRequest(
            port=port,
            host=host,
            cwd=cwd,
            token=token,
            profile=profile,
            permission_mode=permission_mode,
            auth_mode=auth_mode,
            bash_timeout=bash_timeout,
            skills_dir=_skills_dir(skills_dir),
        ),
    )


@app.command("handoff")
def handoff(
    packet: str = typer.Argument(
        ...,
        help='Path to a delegation-packet JSON file, or "-" to read it from stdin',
    ),
    to: Executor = typer.Option(..., "--to", help="Which local agent runs the plan", metavar="TO"),
    cwd: Path | None = typer.Option(
        None,
        "--cwd",
        help="Working directory the executor runs in (default: current dir)",
    ),
    execute: bool = typer.Option(
        False,
        "--execute",
        help="Actually launch the executor. Without it, print the assembled command (dry-run)",
        metavar="EXECUTE",
    ),
) -> None:
    """Executor handoff — feed a delegation packet to Codex / Claude Code to run"""
    _dispatch(build_runtime(), HandoffRequest(packet=packet, to=to, cwd=cwd, execute=execute))


@app.command("init")
def init(
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing token",
        metavar="FORCE",
    ),
) -> None:
    """One-time setup — generate an auth token at ~/.chatgpt-use/auth.json and print
    the next steps (the `mcp` command auto-loads it when --token is omitted)"""
    _dispatch(build_runtime(), InitRequest(force=force))


@app.command("work")
def work(
    task: str = typer.Argument(
        ...,
        help="The task for ChatGPT to carry out on the local project via its connector tools",
    ),
    retries: int = typer.Option(
        WORK_RETRIES,
        "--retries",
        help=(
            "DEPRECATED and ignored: the flag no longer changes anything. It used to re-nudge "
            "ChatGPT when its report looked thin, which was removed because a thin summary "
            "does not prove the tools did not run — re-sending could repeat work that had "
            "already happened. Kept so existing commands still parse"
        ),
        metavar="RETRIES",
    ),
    loop: bool = typer.Option(
        False,
        "--loop",
        help=(
            "Keep the task going across turns: ChatGPT ends each report with `STATUS: DONE` "
            'or `STATUS: CONTINUE`, and we auto-send "continue" until it says DONE or '
            "`--max-turns` is hit. Lets one task span many tool steps. DONE only ends the "
            "loop; it does not make the run `completed` (see the command help)"
        ),
        metavar="LOOP",
    ),
    max_turns: int = typer.Option(
        WORK_MAX_TURNS,
        "--max-turns",
        help="Hard cap on turns when --loop is set (each turn is one model reply)",
        metavar="MAX_TURNS",
    ),
    connector: str = typer.Option(
        DEFAULT_CONNECTOR,
        "--connector",
        help=(
            "The ChatGPT app (MCP connector) to @-mention into each message so the turn can "
            "call its tools. Empty: mention none"
        ),
        metavar="CONNECTOR",
    ),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
    close_tab: bool = typer.Option(False, "--close-tab", help=CLOSE_TAB_HELP, metavar="CLOSE_TAB"),
) -> None:
    """Closed loop — dispatch a task to ChatGPT which DOES it on the local project via
    its chatgpt-use MCP connector (read/build/test/logs), then reports back. Requires
    the connector connected + an `mcp --profile full` server running. ALWAYS exits
    `incomplete`: the connector returns no request-correlated record of what it ran,
    so this side cannot confirm the task was carried out (issue #62). The transcript
    is the result — treat it as a report, not as proof"""
    _dispatch(
        build_runtime(),
        WorkRequest(
            task=task,
            loop=loop,
            max_turns=max_turns,
            connector=connector,
            channel=_channel(profile, session, project, timeout, model, busy, close_tab),
        ),
    )


@app.command("refresh")
def refresh(
    connector: str = typer.Option(
        DEFAULT_CONNECTOR,
        "--connector",
        help="Display name of the connector to refresh in ChatGPT settings",
        metavar="CONNECTOR",
    ),
    url: str | None = typer.Option(
        None,
        "--url",
        help="Override the settings URL to open (default: the Connectors settings page)",
        metavar="URL",
    ),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
    close_tab: bool = typer.Option(False, "--close-tab", help=CLOSE_TAB_HELP, metavar="CLOSE_TAB"),
) -> None:
    """Refresh the chatgpt-use connector in ChatGPT settings (re-runs tools/list). Run
    this after restarting the `mcp` server so ChatGPT re-discovers the tools"""
    _dispatch(
        build_runtime(),
        RefreshRequest(
            connector=connector,
            url=url,
            channel=_channel(profile, session, project, timeout, model, busy, close_tab),
        ),
    )


@app.command("agent-mcp")
def agent_mcp(
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
) -> None:
    """Caller-facing MCP server on stdio: ask / status / resume / cancel as tools for
    any MCP-capable agent (Codex, Claude Code, …). Unlike `mcp`, which ChatGPT calls
    over a tunnel, this one is called BY your agent and exposes no file or shell
    tools"""
    _dispatch(
        build_runtime(),
        AgentMcpRequest(channel=_channel(profile, session, project, timeout, model, busy)),
    )


@app.command("status")
def status(
    request_id: str = typer.Argument(..., help="The id given to `ask --request-id`"),
) -> None:
    """Report what happened to an `ask --request-id` request, from its receipt. Never
    touches the browser"""
    _dispatch(build_runtime(), StatusRequest(request_id=request_id))


@app.command("resume")
def resume(
    request_id: str = typer.Argument(..., help="The id given to `ask --request-id`"),
    output_schema: Path | None = typer.Option(
        None,
        "--output-schema",
        help="Validate the reply against this JSON Schema, as `ask --output-schema` does",
        metavar="FILE",
    ),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
) -> None:
    """Pick up an `ask --request-id` request whose caller lost it: wait for its reply on
    the server without sending anything. Prints one JSON envelope"""
    _dispatch(
        build_runtime(),
        ResumeRequest(
            request_id=request_id,
            output_schema=output_schema,
            channel=_channel(profile, session, project, timeout, model, busy),
        ),
    )


@app.command("cancel")
def cancel(
    request_id: str = typer.Argument(..., help="The id given to `ask --request-id`"),
    profile: str = typer.Option(DEFAULT_PROFILE, "--profile", help=PROFILE_HELP, metavar="PROFILE"),
    session: str | None = typer.Option(None, "--session", help=SESSION_HELP, metavar="SESSION"),
    project: str = typer.Option(DEFAULT_PROJECT, "--project", help=PROJECT_HELP, metavar="PROJECT"),
    timeout: int = typer.Option(DEFAULT_TIMEOUT, "--timeout", help=TIMEOUT_HELP, metavar="TIMEOUT"),
    model: str | None = typer.Option(None, "--model", help=MODEL_HELP, metavar="MODEL"),
    busy: BusyPolicy = typer.Option(DEFAULT_BUSY, "--busy", help=BUSY_HELP, metavar="BUSY"),
) -> None:
    """Stop the generation behind an `ask --request-id` request; reports `cancelled` only
    when the conversation record confirms it"""
    _dispatch(
        build_runtime(),
        CancelRequest(
            request_id=request_id,
            channel=_channel(profile, session, project, timeout, model, busy),
        ),
    )


@app.command("upgrade")
def upgrade(
    check: bool = typer.Option(
        False,
        "--check",
        help="Only report `current -> latest` and the skill installs; change nothing",
        metavar="CHECK",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Like --check, as JSON: {name, current, latest, update_available, skills}",
        metavar="JSON",
    ),
) -> None:
    """Install the latest release (through the route chatgpt-use was installed with)
    and refresh the installed skill. `--check` / `--json` change nothing"""
    _dispatch(build_runtime(), UpgradeRequest(check=check, json_output=json_output))


def main() -> None:
    """The `chatgpt-use` console script."""
    app()


if __name__ == "__main__":
    main()
