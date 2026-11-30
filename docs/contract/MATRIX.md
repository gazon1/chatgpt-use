# The contract matrix, command by command

One row per public command, with the eight things a migration can break. The
authority is [`contract.json`](contract.json); this table exists so a reviewer
can see, for every command, what was checked and what is merely asserted.

**How to read the Disposition column:** `preserve` / `intentional_change` /
`bug` / `deprecated` / `undocumented`, as defined in [`BASELINE.md`](BASELINE.md).
A row with no note is `preserve` against the pinned tree.

**How to read the Tests column:** the offline test that decides the behavior
today, or `none` with the reason. `none` is the honest entry — it is not a pass.

## The shared channel surface

`ask`, `run`, `review`, `serve`, `work`, `refresh`, `resume`, `cancel` and
`agent-mcp` share `--profile`, `--session`, `--project`, `--timeout`, `--model`
and `--busy`. The defaults are in `contract.json` → `cli`, and two of them are
not the clap default:

| Flag | Port this | Why not the clap value |
|---|---|---|
| `--session` | `chatgpt-web` | clap has no default; the runtime picks the shared window |
| `--model` | the account's current level (`null`) | clap has no default; `work` overrides to `instant` |
| `--timeout` (`work`) | `1200` | clap says `300`; `work` raises it, and raises an explicit smaller value too |

Concurrency, cancel and submit semantics are **one** contract, not one per
command: global ChatGPT concurrency is exactly 1 through the surface lock at
`~/.chatgpt-web.lock`; a named session selects a tab and does not authorize a
parallel turn; cancellation kills only the invocation-owned `chrome-use`
process; an ambiguous submit is never resent.

## The matrix

| Command | Args & defaults | Validation | Env / config | Side effects | stdout / stderr | Exit | Failure & recovery | Disposition | Tests |
|---|---|---|---|---|---|---|---|---|---|
| `ask` | `PROMPT` required; `--file`×, `--image`×, `--mode` (ask), `--json`, `--stdin` (auto), `--no-stdin`, `--output-schema`, `--request-id` | `--stdin` and `--no-stdin` conflict → exit 2; image must be png/jpg/jpeg/gif/webp and a file; id alphabet | `HOME`, pacing vars, update-check vars | ledger line; receipt when `--request-id`; image upload mutates the conversation | reply text, or one JSON envelope on stdout; progress on stderr | per status; `--json`/`--output-schema` pick the code | `submission_unknown` is terminal, never retried; stdin read fails loudly, not silently empty | `preserve` | `cmd::ask::tests::compose_puts_files_then_stdin_then_prompt`, `…::images_are_checked_before_anything_is_sent`, `…::a_late_first_byte_fails_rather_than_dropping_the_context`, `…::empty_stdin_is_no_context` |
| `run` | `TASK` required; `--cwd`, `--approve`, `--max-steps` (40), `--permission-mode` (trusted) | permission-mode ∈ {safe, trusted, dangerous}; cwd must exist | `HOME`, pacing, update-check | tools write into `--cwd`; the channel records page-load and send events; no ledger line of its own | final answer on stdout | 1 on any error (it prints no envelope) | tool errors go back to the model, not to the caller's exit code | `preserve` (experimental product; see `MIGRATION.md`) | none — `run` has no unit tests; the tool layer is covered under `tools` |
| `review` | `--base` (main), `--focus`, `--max-steps` (20), `--keep` | the base must resolve; an unknown base says how to fix it | `HOME`, pacing | throwaway `git worktree` created, the patch copied in, removed unless `--keep`; ledger line | the model's answer; the kept worktree path on stderr | 1 on any error | a stale worktree registration is pruned, not fatal | `preserve` | `cmd::review::tests::the_review_worktree_holds_the_whole_change_and_goes_away`, `…::an_unknown_base_says_how_to_fix_it`, `…::the_reviewer_gets_only_read_only_tools` |
| `serve` | `--port` (8787), `--host` (127.0.0.1) + channel flags | request body must parse; `model` and `messages` required | as `ask` | binds a TCP port; the channel records page-load and send events in the ledger; no file of its own | HTTP only; nothing on stdout except startup lines | n/a (a server) | a channel failure is a **200** with an explanatory text block, not a 5xx | `preserve` | `cmd::serve::tests::sse_frame`, `…::error_response`, `…::error_sse_body`; HTTP shape also in `contract.json` → `serve` |
| `mcp` | `--port` (8788), `--host`, `--cwd`, `--token`, `--profile` (read-only), `--permission-mode` (safe), `--auth-mode` (token), `--bash-timeout` (300), `--skills-dir` | path args are workspace-sandboxed (absolute, `..` and symlink escapes rejected); `--auth-mode oauth` requires the OAuth routes | `HOME`; token from `~/.chatgpt-use/auth.json` when `--token` is absent | binds a TCP port; the `bash` tool keeps a persistent shell with its own cwd/env; no ledger line of its own | HTTP/JSON-RPC only | n/a (a server) | unauthorized is JSON-RPC `-32000`; unknown method `-32601`; parse error `-32700` | `preserve` | `cmd::mcp::tests::dispatch`, `…::respond_json`, `…::respond_not_found` |
| `agent-mcp` | channel flags only, as call defaults | tool arguments are validated per tool | as `ask` | receipt + cancel marker per request; the channel records page-load and send events; no ledger line of its own | newline-delimited JSON-RPC on stdio | n/a (a server) | a tool call returns `busy` at once (it never queues); an mcp-owned request is cancelled through its marker, never by signal | `preserve` | `cmd::agent_mcp::tests::initialize_result`, `…::tool_list`, `…::tool_result`; `tests/agent_mcp_stdio.rs` |
| `handoff` | `PACKET` required (file or `-`); `--to` required (codex\|claude-code), `--cwd`, `--execute` | packet must parse as `DelegationPacket`; only `verdict: proceed` passes | `HOME` | ledger line **always**, dry-run included; with `--execute`, also spawns the executor | the assembled command (dry-run) or the executor's output | 1 on a blocked/revise verdict or a parse error | a `revise`/`blocked` verdict is refused, not run | `preserve` | `cmd::handoff::tests::test_verdict_blocked_returns_err`, `…::test_verdict_revise_returns_err`, `…::test_render_instruction_proceed` |
| `init` | `--force` | refuses to overwrite without `--force` | writes `~/.chatgpt-use/auth.json` | creates the state dir, writes the token, mode 0600 on unix | the token and next steps | 1 on error | an existing token is kept unless `--force` | `preserve` | none — `init` has no unit test; the path is exercised through `mcp --token` |
| `work` | `TASK` required; `--retries` (1), `--loop`, `--max-turns` (8), `--connector` (chatgpt-use) + channel flags | floor of `1200` s on `--timeout`; model defaults to `instant` | `HOME`, pacing | ledger line; drives the MCP connector | the model's report | 1 on error | a thin/hedged report is retried up to `--retries` | `preserve` (experimental product) | `cmd::work::tests::status_done_detected_at_tail`, `…::thin_report_accepts_real_output`, `…::thin_report_flags_hedging` |
| `refresh` | `--connector` (chatgpt-use), `--url` (the Connectors settings page) + channel flags | — | `HOME` | opens the settings page in the browser; ledger line | progress on stderr | 1 on error | — | `preserve` | none — no unit test; the URL default is in `contract.json` |
| `status` | `REQUEST_ID` required, no other flags | id alphabet; the id must have a receipt | `HOME` | **reads only** — creates nothing, writes nothing | one JSON object on stdout, or `error: …` on stderr | 1 when there is no readable receipt | a receipt that exists but is corrupt reads as **taken**, not as free | `preserve`; the "not an envelope" shape is `undocumented` | `receipt::tests::only_a_proven_unsent_request_frees_its_id`, `…::a_dead_owner_is_never_read_as_not_sent`; `tests/contract_cli.rs::status_with_an_unknown_id_fails_the_same_way` |
| `resume` | `REQUEST_ID` required; `--output-schema`; channel flags | id alphabet; a live owner is never attached to | `HOME`, pacing | updates the receipt; never sends | one JSON envelope | per status | a detached request attaches to its conversation; one with no conversation is `submission_unknown`, never resent | `preserve` | `cmd::resume::tests::attaches_to_a_detached_request_with_a_conversation`, `…::never_attaches_under_a_live_owner`, `…::a_request_without_a_conversation_is_submission_unknown_not_resent` |
| `cancel` | `REQUEST_ID` required + channel flags | id alphabet | `HOME` | signals the CLI owner, or leaves a cancel marker for an mcp owner; updates the receipt | one JSON envelope, always with `request_id` | **0** for `cancelled` and `already_finished`, per status otherwise | reports `cancelled` only when the conversation record confirms it | `preserve` | `cmd::cancel::tests::an_mcp_owner_is_never_signalled`, `…::only_a_recorded_cancel_counts_as_cancelled`, `…::outcome_status` |
| `upgrade` | `--check`, `--json` | — | `HOME`, `GITHUB_TOKEN`, `XDG_CACHE_HOME`, `CHATGPT_USE_INSTALL_DIR`, `CHATGPT_USE_VERSION`, `CGU_BIN_DIR` | reinstalls through the detected route; refreshes the installed skill | the version line, or JSON with `--json` | the process exit code is the command's own | `--check` changes nothing | `preserve` | `cmd::upgrade::tests::json_shape`, `…::routes`, `…::finds_plugin_copy_and_clone` |

## Where the matrix is thin, and why

Three commands have no unit test of their own: `run`, `init` and `refresh`.

- `run` and `refresh` are **browser-driven end to end**. Every offline path they
  have is the channel and tool layer, which is tested there. A test that fakes
  the browser would assert the fake.
- `init` writes one file and prints next steps. Its path is covered through
  `mcp`, which loads the file `init` writes.

These are recorded as `none` rather than quietly counted as covered. Closing
each gap belongs to #12 (the offline test foundation), not to this contract.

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

## Related

- [`BASELINE.md`](BASELINE.md) — the pinned tree and the dispositions.
- [`CLI.md`](CLI.md) — the same surface in prose, with the rules spelled out.
- [`README.md`](README.md) — the parity gates the Python port is measured by.
