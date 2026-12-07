# The CLI contract

Everything a caller can observe from `chatgpt-use`, frozen. The machine-readable
copy of the same facts is [`contract.json`](contract.json); this file is the
prose that explains what the JSON means. Where they disagree, the JSON wins —
it is the normative document, this file is only the prose.

**What is normative.** The command tree, the flag names, the defaults, the
values a flag accepts, the exit codes, the JSON envelopes, the file paths and
the environment variables. A port must match these.

**What is not normative.** The wording of `--help`. The retired reference
rendered it with clap; this tree renders it with Typer, and the two do not
look the same. `help.txt` is kept as a snapshot of today's output, not as a
target.

## Commands

| Command | What it does | Touches the browser |
|---|---|---|
| `ask` | Mode 1 · one-shot question, optional file/image context, no tools | yes |
| `run` | Mode 2 · ChatGPT drives local tools in an agent loop | yes |
| `review` | ChatGPT reviews the change against `--base` in a throwaway worktree | yes |
| `serve` | Mode 3 · Anthropic-compatible `/v1/messages` endpoint | yes |
| `mcp` | MCP server over HTTP, exposing project tools to ChatGPT | no (server) |
| `agent-mcp` | MCP server over stdio, exposing ask/status/resume/cancel | yes (per call) |
| `handoff` | Hand a delegation packet to Codex / Claude Code | no |
| `init` | Write an auth token to `~/.chatgpt-use/auth.json` | no |
| `work` | Closed loop: ChatGPT does the task through the MCP connector | yes |
| `refresh` | Re-run the connector's `tools/list` in ChatGPT's settings | yes |
| `status` | Report a request's receipt | **never** |
| `resume` | Wait for a lost request's reply without sending anything | yes |
| `cancel` | Stop a request's generation | yes |
| `upgrade` | Install the latest release, refresh the installed skill | no |

## Flags

Every flag, its default and the values it accepts. `--help` for the exact
wording; this is the table.

**Two kinds of default.** The tables below give the *runtime* default — the value
that actually applies when the flag is absent. Some of those values are decided
by clap, some by the code at run time, and the two do not always agree (a flag
whose clap default is `300` may run with `1200`; a flag with no clap default at
all still has one in practice). `contract.json` records both under each arg:
`default` is what clap declares, `effective_default` is
`{value, meaning}` — the resolved value and why it is that value. `null` in
`effective_default.value` means "no fixed value: it depends on the account, the
machine or the input", and `meaning` says which. Where the two fields disagree,
`effective_default` is the one to port.

### Shared channel flags

`ask`, `run`, `review`, `serve`, `work`, `refresh`, `resume`, `cancel` and
`agent-mcp` all take these.

| Flag | Default | Meaning |
|---|---|---|
| `--profile` | `auto` | Which Chrome profile to drive: `auto`, `relay`, or a profile name like `Profile 3`. |
| `--session` | the shared `chatgpt-web` session | The chrome-use session name. Override only to get a separate tab. |
| `--project` | `chatgpt-use` | The ChatGPT Project to file the conversation under. Empty means a plain chat. |
| `--timeout` | `300` | Wall-clock budget per model turn, in seconds. `work` raises it to at least `1200` (building and testing take minutes); an explicit `--timeout` below that floor is raised too. A turn that runs out of this budget gets one bounded recovery grace of at most 40 seconds more: the conversation record is asked once (30s) and a blocking dialog is probed once (10s), so that a reply which exists is not reported as a timeout. |
| `--model` | the account's current level | Composer Intelligence level: `instant`, `medium`, `high`, `extra high`, `pro`, `current`, or a raw menu label. The default is the account's current level — the picker is left alone — except for `work`, which needs a non-Pro model and therefore defaults to `instant`. |
| `--busy` | `wait` | What to do when another run holds the ChatGPT window: `wait` (queue behind it) or `fail` (error kind `busy`, without touching the browser). |

`agent-mcp` takes `--busy` but ignores it: a tool call never queues, it returns
`busy` at once.

### `ask`

| Flag | Default | Meaning |
|---|---|---|
| `PROMPT` (positional, required) | — | The question to send. |
| `--file` | — | File whose contents are prepended as context. Repeatable. |
| `--image` | — | Image attached to the message (png, jpg, jpeg, gif, webp). Repeatable. Plain ask mode only. |
| `--mode` | `ask` | `ask` · `plan` · `review` · `debug` · `research`. The non-ask modes send a delegation packet and parse a structured reply. |
| `--json` | off | Print one JSON envelope instead of text. |
| `--stdin` | auto | Read stdin as context, waiting for it to close. By default stdin is read only when it is not a terminal and data arrives within a few seconds. |
| `--no-stdin` | off | Never read stdin. Conflicts with `--stdin`. |
| `--output-schema` | — | JSON Schema file to validate the reply against. Implies JSON output. Plain ask mode only. |
| `--request-id` | — | Caller-chosen id (letters, digits, `.` `_` `-`, up to 128 chars) recorded in a receipt. |

### `run`

| Flag | Default | Meaning |
|---|---|---|
| `TASK` (positional, required) | — | The task ChatGPT carries out by calling local tools. |
| `--cwd` | the current directory | Where the tools operate. |
| `--approve` | off | Ask before each side-effecting tool call. |
| `--max-steps` | `40` | Cap on agent-loop iterations. |
| `--permission-mode` | `trusted` | `safe` · `trusted` · `dangerous` — how `bash` is gated. |

### `review`

| Flag | Default | Meaning |
|---|---|---|
| `--base` | `main` | The ref to review the change against (merge-base with HEAD). Uncommitted and untracked work is included. |
| `--focus` | — | Extra direction for the reviewer. |
| `--max-steps` | `20` | Cap on tool rounds. |
| `--keep` | off | Leave the review worktree in place (its path is printed). |
| `--conversation` | — | Name of a persistent ChatGPT conversation. The first run creates one and stores its id under `~/.chatgpt-use/conversations/`; later runs with the same name reopen it. If the id cannot be written, the run fails and says the prompt was sent — the next run of that name creates another conversation. |
| `--chat-title` | — | Visible title of that conversation, set through the page's own UI (for example `#3373`). Distinct from `--conversation`, which is the local name. A new conversation is named as soon as it has an id, so a review that fails later still leaves a named chat. An empty title is refused: it is not a title, and it would be read as "no title asked for". |
| `--dry-run` | off | Print the exact first message the review would send, byte for byte, and send nothing: no browser, no chat, no tool runs. Diagnostics go to stderr, so `review --dry-run > prompt.txt` writes the payload alone. |

### `serve`

| Flag | Default | Meaning |
|---|---|---|
| `--port` | `8787` | Port for the Anthropic-compatible endpoint. |
| `--host` | `127.0.0.1` | Bind host. |
| `--token` | `CHATGPT_USE_SERVE_TOKEN` | Shared secret callers must present as a Bearer token. Required when `--host` is not loopback. An explicit `--token` wins over the environment; an empty value counts as no token. |

### `mcp`

Note: `mcp`'s `--profile` is the **tool profile**, not the Chrome profile.

| Flag | Default | Meaning |
|---|---|---|
| `--port` | `8788` | Port for the local MCP server. |
| `--host` | `127.0.0.1` | Bind host. |
| `--cwd` | the current directory | Root directory the exposed tools operate in. |
| `--token` | the token in `~/.chatgpt-use/auth.json` | Shared secret required to call the server. |
| `--profile` | `read-only` | `read-only` (read_file/list_dir/grep + git_*) or `full` (also write_file/edit_file/bash). |
| `--permission-mode` | `safe` | `safe` · `trusted` · `dangerous` — how **`bash`** is gated under `--profile full`. It gates nothing else: a remote caller has nobody to ask, so `write_file` and `edit_file` are **auto-approved** on this server in every mode, and the startup banner says so. A token for `--profile full` can change files in the workspace. |
| `--auth-mode` | `token` | `token` (shared-secret Bearer). `oauth` serves the OAuth 2.1 + PKCE authorization server; the shared secret unlocks the authorization form, and the bearer is the access token it issues. |
| `--bash-timeout` | `300` | Per-command timeout for the persistent `bash` terminal; `0` means unlimited. |
| `--skills-dir` | `~/.claude/skills` | Directory exposed to `list_skills`/`read_skill`. An empty string disables skill discovery. |

### `work`

**Experimental: it always exits `incomplete`.** This is a limitation, not a
finished end-to-end workflow. The connector runs the tools upstream and returns no
request-correlated record of what it executed, so this side cannot confirm that the
task was carried out (#62). It sends a task and returns the report; it cannot
say the work happened.

The transcript is the result: read it as a report, not as proof. A `STATUS: DONE`
from the model ends the loop; it does not complete the run. Neither a text
heuristic nor a global ledger count can settle this — both were tried and
rejected, because text is the model's own claim and the count is not correlated
with this request. Whether a reliable correlation can be obtained from the
connector at all is the open question in #62; if it cannot, this limitation is
permanent and `run`/`review` (which drive their own tools) are the workflows that
report real completion.

| Flag | Default | Meaning |
|---|---|---|
| `TASK` (positional, required) | — | The task ChatGPT carries out on the project through its connector tools. |
| `--retries` | `1` | Deprecated and ignored. It used to re-nudge a report that looked thin; a thin summary does not prove the tools did not run, so re-sending could repeat work. Kept so existing commands parse. |
| `--loop` | off | Keep going across turns until ChatGPT says `STATUS: DONE` or `--max-turns` is hit. The marker only ends the loop; the run is still `incomplete` for the reason above. |
| `--max-turns` | `8` | Hard cap on turns when `--loop` is set. |
| `--connector` | `chatgpt-use` | The ChatGPT app to @-mention. Empty mentions none. |

### `refresh`

| Flag | Default | Meaning |
|---|---|---|
| `--connector` | `chatgpt-use` | Display name of the connector to refresh. |
| `--url` | the Connectors settings page | Override the settings URL to open. |

### `handoff`

| Flag | Default | Meaning |
|---|---|---|
| `PACKET` (positional, required) | — | Path to a delegation-packet JSON file, or `-` for stdin. |
| `--to` (required) | — | `codex` or `claude-code`. |
| `--cwd` | the current directory | Where the executor runs. |
| `--execute` | off | Actually launch the executor. Without it, print the command (dry-run). |

### `init`

| Flag | Default | Meaning |
|---|---|---|
| `--force` | off | Overwrite an existing token. |

### `status`, `resume`, `cancel`

| Command | Flags |
|---|---|
| `status` | `REQUEST_ID` (positional, required). No other flags: it never touches the browser. |
| `resume` | `REQUEST_ID` (positional, required), `--output-schema FILE`, plus the shared channel flags. |
| `cancel` | `REQUEST_ID` (positional, required), plus the shared channel flags. |

### `agent-mcp`

The shared channel flags only, as defaults for every tool call. A tool call may
override model, project and timeout.

### `upgrade`

| Flag | Default | Meaning |
|---|---|---|
| `--check` | off | Only report `current -> latest` and the skill installs; change nothing. |
| `--json` | off | The same, as JSON: `{name, current, latest, update_available, skills}`. |

## Side effects and offline test coverage

**Where each command writes and what it prints is normative**, and lives in
`contract.json` → `output`: for every command, what goes to stdout, what goes to
stderr, and which state it may create. A test asserts the section covers every
command and that `status` declares no writes.

The table below is the same facts in prose, plus the one thing the JSON does not
carry: **which offline test decides each command**. That column is informative —
a command with no unit test says `none` and why, which is a gap, not a pass. The
dispositions are defined in [`BASELINE.md`](BASELINE.md).

**One process-wide effect applies to every command.** Before dispatching,
`main` runs the once-a-day release check: it may read and write
`${XDG_CACHE_HOME:-~/.cache}/chatgpt-use/update-check.json` and may fetch the
release list. That is true of `status` too, so `status` is read-only about
*requests*, not literally about the filesystem. `CI`,
`CHATGPT_USE_NO_UPDATE_CHECK` or `USE_NO_UPDATE_CHECK` turn it off. It never
writes to stdout.

| Command | Side effects | Offline test |
|---|---|---|
| `ask` | ledger line; a receipt when `--request-id` is set; an image upload mutates the conversation | `cmd::ask::tests::compose_puts_files_then_stdin_then_prompt`, `…::images_are_checked_before_anything_is_sent`, `…::a_late_first_byte_fails_rather_than_dropping_the_context`, `…::empty_stdin_is_no_context` |
| `run` | tools write into `--cwd`; the channel records page-load and send events; no ledger line of its own | none — browser-driven end to end; the tool layer is covered under `tools` |
| `review` | a throwaway `git worktree`, removed unless `--keep`; ledger line | `cmd::review::tests::the_review_worktree_holds_the_whole_change_and_goes_away`, `…::an_unknown_base_says_how_to_fix_it`, `…::the_reviewer_gets_only_read_only_tools` |
| `serve` | binds a TCP port; the channel records page-load and send events; no file of its own | `cmd::serve::tests::sse_frame`, `…::error_response`, `…::error_sse_body` |
| `mcp` | binds a TCP port; the `bash` tool keeps a persistent shell with its own cwd/env; no ledger line of its own | `cmd::mcp::tests::dispatch`, `…::respond_json`, `…::respond_not_found` |
| `agent-mcp` | receipt and cancel marker per request; channel events; no ledger line of its own | `cmd::agent_mcp::tests::initialize_result`, `…::tool_list`, `…::tool_result`; `tests/agent_mcp_stdio.rs` |
| `handoff` | ledger line **always**, dry-run included; with `--execute`, also spawns the executor | `cmd::handoff::tests::test_verdict_blocked_returns_err`, `…::test_verdict_revise_returns_err`, `…::test_render_instruction_proceed` |
| `init` | creates the state dir, writes `auth.json`, mode 0600 on unix | none — the path is covered through `mcp`, which loads the file `init` writes |
| `work` | ledger line; drives the MCP connector | `tests/python/test_workflows.py::test_an_ambiguous_or_stale_status_marker_is_not_done`, `…::test_a_final_done_marker_is_done`, `…::test_a_thin_report_is_never_re_sent` |
| `refresh` | opens the settings page in the browser; ledger line | none — browser-driven end to end |
| `status` | **no request state**: creates no receipt, marker or ledger line, and never touches the browser. It does inherit the process-wide update check (below) | `receipt::tests::only_a_proven_unsent_request_frees_its_id`; `tests/contract_cli.rs::status_with_an_unknown_id_fails_the_same_way` |
| `resume` | updates the receipt; never sends | `cmd::resume::tests::attaches_to_a_detached_request_with_a_conversation`, `…::never_attaches_under_a_live_owner`, `…::a_request_without_a_conversation_is_submission_unknown_not_resent` |
| `cancel` | three routes by receipt: settled touches nothing; a live owner is signalled (or marked, for an `agent-mcp` server); a dead owner with a conversation is attached to and stopped server-side, which takes the surface lock; updates the receipt | `cmd::cancel::tests::an_mcp_owner_is_never_signalled`, `…::only_a_recorded_cancel_counts_as_cancelled`, `…::outcome_status` |
| `upgrade` | reinstalls through the detected route; refreshes the installed skill | `cmd::upgrade::tests::json_shape`, `…::routes`, `…::finds_plugin_copy_and_clone` |

Closing a `none` belongs to #12 (the offline test foundation), not to this
contract.

## The request lifecycle, in one place

The states below are the corpus cases, not a separate invention. `id` is the
stable handle; only `failed` + `submitted: no` frees an id.

| Transition | Trigger | Corpus case | Test |
|---|---|---|---|
| accepted → submitted | the prompt provably reached the composer and Enter landed | 1.1, 3.1 | `contract::corpus::tests::case_1_1_an_unpinned_turn_is_not_blocked`, `…case_3_1_…` |
| submitted → completed | the assistant turn finished and the reply matches the pinned conversation | 4.1 | `…case_4_1_an_unfinished_turn_yields_no_reply` |
| drifted | the tab shows another conversation; steer back once, then fail closed | 1.3 | `…case_1_3_a_drifted_conversation_fails_closed` |
| poll lost | one miss is a hiccup; three mean reattach | 2.3 | `…case_2_3_one_miss_does_not_reattach` |
| ambiguous | Enter pressed, no evidence; typed `submit_unknown`, never resent | 3.1 | `…case_3_1_…` |
| cancelled | the reply was stopped and the conversation record confirms it | — | `cmd::cancel::tests::only_a_recorded_cancel_counts_as_cancelled` |

Cases that need a live browser are listed in
[`failure-corpus.json`](failure-corpus.json) with `automated: false` and the
reason. They are unverified, not passing.

## Output

### stdout

- `ask` without `--json`/`--output-schema`: the reply text, one line.
- `ask --json`, `ask --output-schema`, `resume`: **one** JSON envelope, one
  line. `ask --mode plan|review|debug|research --json` prints the parsed
  delegation packet instead of an envelope.
- `status`: one JSON object with the receipt's fields — `request_id`, `state`,
  `submitted`, `conversation_id`, `outcome`, `error`, `created_at`,
  `updated_at`. It is not a status/error envelope.
- `cancel`: one JSON envelope, always carrying `request_id`.
- `run`, `review`, `work`: the model's answer.
- `handoff`: the assembled command (dry-run) or the executor's output.
- `init`: the token and the next steps.
- `upgrade`: the version line and the skill installs.

### stderr

Everything else: progress lines, the heartbeat while a reply generates, the
wait line when another run holds the ChatGPT window, warnings, and errors.
**stdout carries the result and nothing else**, so a caller can pipe it.

An unhandled error prints `error: <message>` on stderr and exits 1.

### The envelopes

```json
{"status": "completed", "result": {"text": "..."}, "conversation_id": "...", "request_id": "..."}
```

| Field | When |
|---|---|
| `status` | always |
| `result` | when there is a result to report |
| `error` | `{kind, message, submitted}` on a failure; `submitted` is `no` · `yes` · `unknown` |
| `conversation_id` | once ChatGPT has assigned one |
| `request_id` | when the request has a receipt |
| `raw`, `errors` | on `unparseable` / `schema_violation` |

The full examples are in `contract.json` → `envelopes`.

## Exit codes

A shell caller branches on the code, never on the message.

| Code | Status |
|---|---|
| 0 | `completed` (and `cancel`'s `cancelled` / `already_finished`) |
| 1 | anything else that failed without a status of its own |
| 2 | usage error (clap) |
| 3 | `schema_violation` |
| 4 | `unparseable` |
| 5 | `incomplete` |
| 6 | `unavailable` (login required, rate limited, session or page unavailable) |
| 7 | `busy` |
| 8 | `schema_error` (the caller's schema could not be read or compiled) |
| 9 | `duplicate` |
| 10 | `submission_unknown` |
| 11 | `cancelled` |
| 12 | `cancel_requested` |

`cancel` exits **0** for both `cancelled` and `already_finished` — read
`status` to tell them apart. Only `completed` exits 0 everywhere else.

The typed failures and the status each maps to:

| Error kind | Status |
|---|---|
| `login_required`, `rate_limited`, `session_unavailable`, `page_blocked` | `unavailable` |
| `not_submitted` | `failed` |
| `submit_unknown` | `incomplete` |
| `busy` | `busy` |
| `timeout` | `failed` |
| `duplicate_request` | `duplicate` |
| `cancelled` | `cancelled` |
| `cancel_requested` | `cancel_requested` |
| `incomplete` | `incomplete` |

The kind names the failure; the status is what the envelope says. They are
different vocabularies on purpose.

## State and configuration

| Path | What it holds |
|---|---|
| `~/.chatgpt-use/` | The state directory. |
| `~/.chatgpt-use/ledger.jsonl` | Append-only audit trail of every request. |
| `~/.chatgpt-use/requests/<id>.json` | One receipt per `ask --request-id`. |
| `~/.chatgpt-use/requests/<id>.<token>.cancel` | A cancel marker for one run of an `agent-mcp` owner. |
| `~/.chatgpt-use/throttle.json` | The account-wide rate-limit cooldown. |
| `~/.chatgpt-use/auth.json` | The bearer token `init` writes and `mcp` loads. |
| `~/.chatgpt-use/projects.json` | The known ChatGPT Projects. |
| `~/.chatgpt-web.lock` | The **surface lock**, deliberately outside the state directory: it guards the shared ChatGPT surface, which other tools lock too. |
| `${XDG_CACHE_HOME:-~/.cache}/chatgpt-use/update-check.json` | The once-a-day release check. |

The home directory is `$HOME` on unix, `$USERPROFILE` or `$HOMEDRIVE`+`$HOMEPATH`
on Windows, and the current directory when none can be found.

## Environment

| Variable | Meaning |
|---|---|
| `HOME` | The home directory the state directory and the lock live in. |
| `USERPROFILE` | The home directory on Windows. |
| `HOMEDRIVE`, `HOMEPATH` | The Windows home drive and path. |
| `XDG_CACHE_HOME` | Where the update-check cache is kept. |
| `PATH` | Where the `chrome-use` binary is looked for. |
| `LOCALAPPDATA` | A Windows install spot searched for `chrome-use` when it is not on `PATH`. |
| `CI` | Suppresses the daily new-version line. |
| `CHATGPT_USE_NO_UPDATE_CHECK` | Suppresses the daily new-version line. |
| `USE_NO_UPDATE_CHECK` | Suppresses the daily new-version line (family-wide). |
| `GITHUB_TOKEN` | Sent to `api.github.com` as a Bearer header — **and only there** — to lift the rate limit on the release lookup. |

Two more groups are read, and both are policy a port must copy:

**Pacing.** The account-wide cooldown and the "you are going too fast" warnings.

| Variable | Default | Meaning |
|---|---|---|
| `CHATGPT_USE_IGNORE_COOLDOWN` | unset | Any non-empty value other than `0` skips the cooldown check. |
| `CHATGPT_USE_WARN_LOADS_PER_HOUR` | `15` | Page loads in the last hour that trigger the pace warning; `0` disables it. |
| `CHATGPT_USE_WARN_SENDS_PER_HOUR` | `40` | Prompts sent in the last hour that trigger the pace warning; `0` disables it. |

**Serve token.** The one secret a caller may put in the environment instead of in
argv, where every process on the machine can read it.

| Variable | Meaning |
|---|---|
| `CHATGPT_USE_SERVE_TOKEN` | The shared secret `serve` asks callers for. An explicit `--token` wins over it; an empty value counts as no token at all. |

**Install scripts.** Not the binary, but part of what a caller observes.

| Variable | Meaning |
|---|---|
| `CHATGPT_USE_INSTALL_DIR` | Where `install.sh` puts the binary; `~/.local/bin` by default. |
| `CHATGPT_USE_VERSION` | The release tag `install.sh` installs; without it the tag is resolved from the API. |
| `CGU_BIN_DIR` | The directory `install.ps1` installs into. |

Nothing else is read, and no other secret is read from the environment: the `bash`
tool rebuilds the child's environment without secret-looking names. A test in
`tests/python/test_contract_coverage.py` checks the contract against the code;
the environment list itself is maintained in
[`contract.json`](contract.json) → `environment`.

## Install, upgrade, release

- **Install**: `curl -fsSL …/install.sh | sh` on unix, `irm …/install.ps1 | iex`
  on Windows. `chrome-use` must be on `PATH` as well, and a Chrome profile
  logged in to chatgpt.com.
- **Upgrade**: `chatgpt-use upgrade` reinstalls through the route it was
  installed with — `uv tool install --force chatgpt-use`, `pipx install
  --force chatgpt-use`, or a reinstall into a checkout — then refreshes each
  copy of the installed skill. `--check` changes nothing; `--json` reports the same thing
  as JSON.
- **Release check**: every other command checks for a newer release at most
  once a day and prints one line to stderr when there is one. The three
  variables above turn it off. Nothing installs until `upgrade` is run.
- **Releasing**: `scripts/release.sh <version>` (`--dry-run` first) tags, waits
  for the release binaries, then syncs the plugin marketplace.
