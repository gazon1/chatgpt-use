# The Python migration plan

> **Status: the Python tree is the implementation, and the Rust reference was
> removed by #20.** This document is kept as the RECORD of how that was done
> and why — the rules and gates are a history, not instructions to follow.
> Where it says "the Rust source stays", read that as what the rule was while
> both implementations existed. What is authoritative NOW is
> `docs/contract/contract.json` and the tests named in the gates; what
> describes the present state is [`architecture.md`](architecture.md) and
> [`testing.md`](testing.md).
>
> **The removal had a condition, and the condition is checked.** #20 removed
> the reference only after the Python tree decided the behavior the reference
> decided, and it removed it in ONE commit, so it is one commit to reverse.
> The condition is checked in the tree by
> `tests/python/test_no_rust_crate.py`: every parity gate below names the
> pytest node IDs that decide it, every one of them has to resolve to a test
> that is in this tree, and the deciding test has to be one the contract
> coverage map holds to the contract section the gate is about.
>
> **The reference was not destroyed with the crate.** It is pinned at the
> baseline commit `decf84581bac0c05dfb45b68c74f0af40f14bfe2` — the tip of
> `main` before this branch — which holds the whole crate, its `Cargo.lock` and
> the contract the crate generated. A comparison or a restore is one checkout
> away:
>
> ```
> git worktree add ../rust-reference decf84581bac0c05dfb45b68c74f0af40f14bfe2
> ```
>
> **What is still open, precisely.** All the gates P1–P14 pass in this tree.
> What is NOT settled is not a parity gap against the reference:
>
> - **#61 (orchestration)** is an open DECISION about the Python
>   implementation: whether `run`/`review` keep the explicit loop or move to
>   LangGraph. The Rust reference cannot answer that question, so keeping the
>   crate would not have advanced it; the explicit loop is the default until
>   an ADR says otherwise.
> - **The DOM fixture gap** — the fixtures the port has not reached — is
>   declared in `tests/python/test_dom_fixtures.py` and owned by #16–#19.
> - **The contract parts that are still owned by an issue** are named in
>   `tests/python/test_contract_coverage.py` (`PENDING`): the per-command
>   output shapes (#16), the runtime environment (#15) and the rest of the
>   MCP HTTP server (#18).
>
> "Migration complete" means the port replaced the reference; it does not mean
> every feature the reference had is finished.
>
> **Which branch carries which issue.** PR #52 is the migration branch, and it
> carries three of the issues above at once, because they are one unit of
> work and each one names the others as its dependency:
>
> - **#17** — the local tool catalog, the executor and the agent workflows.
> - **#18** — the remote MCP server, as far as it is implemented (Streamable
>   HTTP, the token gate, the body and call limits, the shutdown lifecycle).
>   #18's own audit lists that server as "already implemented in PR #52", and
>   #18 stays OPEN for the rest: OAuth (#65), the SDK/FastMCP decision
>   (#63/#64) and the raw-wire coverage (#66).
> - **#20** — the cutover itself. Its acceptance criteria say "Rust source is
>   deleted only in this final cutover issue", and the issue was closed as
>   COMPLETED on 2026-12-03, on this branch: the crate, its sources and its
>   `cargo` CI job are gone, in one commit, with the gates green — and with
>   the reference itself pinned at the baseline commit above, so the cutover
>   stays comparable and reversible.
>
> One branch, three issues, on purpose: #18 consumes #17's tool runtime
> ("remote MCP consumes its tool runtime"), and #20 was gated on the parity
> gates of the work above it. Splitting them would have meant shipping a
> remote server without a runtime to serve, or deleting the reference before
> the port that replaces it was verified.

### The cutover, and the requirement to delete Rust only in #20

The requirement is explicit on both sides. Issue #21 sequences the work:
"Keep #20 final cutover behind all parity gates", and #20's own acceptance
criteria say "Rust source is deleted only in this final cutover issue". The
issue that reserved the deletion is closed (2026-12-03, COMPLETED), and the
deletion is its own commit on this branch: `5a11a93`, "chore!: remove the
Rust crate and its cargo CI job (#20)". It is not a #17 or #18 change that
happened to delete the reference, and
`tests/python/test_no_rust_crate.py::test_the_crate_went_in_one_commit_of_issue_twenty`
checks that: the commit that removed `Cargo.toml` is a commit of #20, it is
an ancestor of this branch's head, and the crate was still there the commit
before it.

The condition the cutover had — that the Python tree decides what the
reference decided — is a check, not a claim. The gate table below names, for
every gate P1–P14, the pytest node IDs that decide it, and
`tests/python/test_no_rust_crate.py` resolves every one of them in this
tree: a node ID that does not name a test that exists fails the cutover's
condition, and so does a gate whose deciding test is not one the contract
coverage map holds to the contract section that gate is about.

What the cutover costs is the ability to build the Rust implementation from
this checkout. The reference itself is not lost with it: it is pinned at the
baseline commit above, and one `git worktree add` brings the whole crate
back — the sources, `Cargo.lock` and the contract it generated — so a
behavior that turns out to be wrong after the merge can still be compared
with, or restored from, the implementation that decided it.

How `chatgpt-use` became a Python implementation without losing behavior, and
without a period where the two disagreed about what the tool does.

The authority for *what* the tool does is the contract in
[`contract/`](contract/). This plan is the authority for *when* things are
built and *how* parity is proven. [`MIGRATION.md`](MIGRATION.md) is the
authority for *which feature is owed at what parity class* — a feature does not
leave the port because it is unimportant.

## Rules that hold throughout

1. **The contract is the arbiter.** Any disagreement between the Rust and the
   Python implementation is settled by `docs/contract/contract.json`, not by
   whichever implementation is newer. That file describes one pinned commit;
   [`contract/BASELINE.md`](contract/BASELINE.md) names it and records every
   deviation from the last release.
2. **Nothing is deleted before its replacement is proven.** *(Discharged.)* The
   Rust source stayed until the port decided the behaviour — the gates that
   describe something the reference DID (P1–P10, P12–P14). #20 removed it last,
   which is what happened. The #61 orchestration decision was never about the
   reference and is still owed; P11 (OAuth) was ported afterwards, against the
   contract rather than against the Rust source.
3. **Offline.** No test in this plan opens chatgpt.com, touches the user's
   Chrome profile, or spends the user's quota. The browser-facing behavior is
   proven against fixtures and the pure decision functions.
4. **Concurrency stays exactly 1.** Across processes, across named sessions,
   across implementations. A named session selects a tab; it does not authorize
   a parallel turn.
5. **Only our own process dies.** A timeout or a cancellation may terminate the
   `chrome-use` CLI process this invocation spawned. Never shared Chrome, never
   the daemon, never another tab.
6. **Ambiguity is never resolved by retrying.** If a submit might have landed,
   the request is reported as `submission_unknown` and is never sent again.

## Phases

### Phase 1 — Specify behavior and architecture

| Issue | What it delivers | Parity gate |
|---|---|---|---|
| **#13** | The frozen contract: the inventory, the golden fixtures, the failure corpus, this plan and the ADR. | The contract files are decided by the Python suite (`test_contract_coverage.py`); a change is a reviewed diff of the JSON. |
| **#6** | The browser-ownership and lock-scope invariants, written down. | The document matches `contract.json` → `paths` and the lock behavior in the code. |
| **#11** | The Python module boundaries and the enforced import direction. | `import-linter` passes with the agreed contracts. |
| **#12** | The offline pytest suite: contract tests, property tests, targeted mutation tests. | The suite runs offline on every platform in CI. |

**Gate to leave Phase 1:** the contract is accepted, the ADR is accepted, and
the boundary map is agreed. No broad porting starts before this.

### Phase 2 — Developer environment and package foundation

| Issue | What it delivers | Parity gate |
|---|---|---|---|
| **#8** | `mise` with a pinned Python, `hk` with the canonical tasks, the lockfile committed. | `hk run` and `mise` reproduce the environment from a clean clone. |
| **#14** | The package, the typed domain contracts, the composition root, the Typer CLI. | The CLI tree matches `contract.json` → `cli`: same commands, flags, defaults and accepted values. Help wording may differ. |

**Gate to leave Phase 2:** `chatgpt-use --help` lists the same commands with
the same flags and defaults as the Rust binary, and `chatgpt-use --version`
prints the same version string.

### Phase 3 — Browser/process correctness and core request lifecycle

| Issue | What it delivers | Parity gate |
|---|---|---|---|
| **#2** | Every `chrome-use` subprocess has a real deadline. | An offline test with a hanging child proves the deadline kills it. |
| **#3** | Cleanup touches only the invocation-owned process. | An offline test proves the daemon, shared Chrome and unrelated pids survive. |
| **#4** | The bounded cross-process lock, with busy and cancelled outcomes. | The lock behaves as `contract.json` → `errors` describes (`busy`, `cancelled`). *(Interoperability with the Rust lock was a requirement while that binary existed; it is checked now against the OS primitives themselves by `test_surface_lock.py`.)* |
| **#5** | The offline OS integration tests for the process and lock behavior. | The tests pass on every declared supported platform. |
| **#15** | The browser channel: small asyncio adapters and a tested turn state machine. | The state machine's transitions match the failure corpus cases 1.1, 1.3, 2.3, 3.1 and 4.1. |
| **#16** | `ask`, the receipts, `status`, `resume`, `cancel`, the structured output. | The envelopes, statuses and exit codes match `contract.json`; the receipt lifecycle matches `contract.json` → `receipts`. |

**Gate to leave Phase 3:** the request lifecycle is parity-proven offline —
the same inputs produce the same envelopes, the same exit codes and the same
receipts as the Rust binary.

### Phase 4 — Product interfaces and workflows

| Issue | What it delivers | Parity gate |
|---|---|---|---|
| **#17** | The local tool catalog/executor/policy and agent workflows. Run/review control flow follows the decision in #61; work remains a separate upstream-MCP workflow. | Tool catalog, schemas, permission modes and result shape match `contract.json` → `tools`; workflow behavior matches the selected architecture ADR. |
| **#61** | A bounded LangGraph-vs-explicit-loop spike for the browser-backed run/review control loop. No runtime dependency is approved before its ADR. | Both candidates pass the same offline behavior cases; ADR records whether LangGraph materially reduces complexity without weakening receipts, cancellation or submission guarantees. |
| **#62** | Make work retries safe when remote MCP side effects are ambiguous; keep this workflow separate from the local run/review loop. | A weak text-only report never authorizes replay; retry requires positive correlated evidence that no tool executed, otherwise return incomplete/ambiguous. **OPEN:** whether request-correlated evidence is obtainable from the connector at all. Two substitutes were tried and rejected — a text heuristic (the model writes its own reply) and a global ledger count (raised by any concurrent client and by a rejected call). Until one exists, `work` always returns `incomplete` and is described as experimental, not as a workflow that reports completion. *(The acceptance criteria of #62 itself are closed: every one of them is decided by a named test — see the cutover gate tables below.)* |
| **#18** | Both MCP servers on the official SDK; remote Streamable HTTP/auth consumes #17's tool runtime. | Routes, JSON-RPC errors, progress, cancellation and auth match `contract.json` → `mcp`; no LangChain MCP client adapter is used as a server. |
| **#19** | The Anthropic-compatible endpoint on Litestar. | The routes, the status codes, the payload shapes and the SSE event order match `contract.json` → `serve`. |

**Gate to leave Phase 4:** every machine-readable interface matches the
contract, checked against fixtures rather than against a live service.

### Phase 4b — Recovery policies

The turn did not always fail — the page did, or the prompt was too long. These
two policies are what the port does about it, and they are decided by the
failure corpus, not by a live browser.

| Issue | What it delivers | Parity gate |
|---|---|---|---|
| **#32** | The browser/page recovery: the chat-loading retry, the bounded in-place reattach, the pinned navigation fallback, the cooldown classification, the stale-page reattach. | The recovery decisions match the failure corpus cases 7.1–7.7, decided offline against fixtures. |
| **#33** | The oversized prompt recovery: the rejection classification, the deterministic reduction of the explicitly reducible context, the terminal error. | The reduction decisions match the failure corpus cases 8.1–8.6, decided offline, and the required content survives the reduction. |

**Gate to leave Phase 4b:** every case of the corpus that names a recovery
policy is decided by a test, and no recovery sends a prompt twice.

### Phase 5 — CI, supply chain and distribution

| Issue | What it delivers | Parity gate |
|---|---|---|---|
| **#9** | CI runs the same `hk` gates as the developer. | A local `hk run` and the CI job run the same tasks. |
| **#10** | The dependency, security, license and workflow checks. | The checks are green and are not bypassable. |
| **#7** | The Rust release packaging is replaced by the Python distribution: the package is published to PyPI and installed with `uv tool install` (persistent) or `uvx` (ephemeral). | A clean install and an upgrade work on every declared platform. |

**Gate to leave Phase 5:** the Python build installs and upgrades the way the
Rust release did, with the same user-visible contract.

### Phase 6 — Final cutover

| Issue | What it delivers | Parity gate |
|---|---|---|---|
| **#20** | Parity is verified, the release and install flows are switched, the user state is migrated if needed, and the Rust sources and Cargo files are removed. — **done**: the crate, its 36 sources and its `cargo test` CI job are gone; `contract.json` is now maintained in the Python tree, held to the code by `test_cli_contract.py`, `test_tools.py`, `test_mcp_remote.py` and `test_contract_coverage.py`. | Every gate P1–P14 passes in the Python tree, and each of them names the pytest node IDs that decide it — `tests/python/test_no_rust_crate.py` resolves every one of them in this tree; the contract suite passes there; the README, `AGENTS.md`, `SKILL.md`, the architecture docs and the release instructions describe the actual Python implementation. The crate went in one commit — the commit of #20 itself, `5a11a93` — and the reference stays pinned at the baseline commit above. |

## Dependencies

```
#13 ──┬─► #6
      ├─► #11 ──► #14
      └─► #12 ──┐
#8  ─────────────┴─► #9, #10
#2, #3, #4, #5 ──► #15 ──► #16 ──┬─► #17
                                   └─► #18
#15 ──► #32 ──┐
#16 ──────────┴──► #33
#15, #16 ──► #17 tool catalog ──► #61 ──► #17 run/review
#53 ─────────────────────────────────► #17 review workspace
#17 tool runtime ─────────────────────► #18 remote MCP
#17 work policy ──────────────────────► #62 work retry safety
#16 ──────────────────────────────────► #19
#7, #9, #10 ──────────────────────► #20
```

- **#13 is the specification gate.** Nothing ports broadly before it is
  accepted.
- **#8 precedes #14 and #9.** The environment and the task runner come first.
- **#2–#6 define the safety behavior #15 depends on.** The turn state machine
  cannot be written before it is known what a deadline and a cancellation may
  kill.
- **#32 needs the channel, #33 needs the request layer.** The recovery
  policies are written down first (#12): the corpus cases 7.1–7.7 and
  8.1–8.6 are the specification both policies have to satisfy.
- **#15 precedes #16 and #19.** The request layer and the HTTP adapter both
  sit on the channel.
- **#16 precedes #17 and #18.** The tool executor and the MCP servers consume
  the application request layer.
- **#61 is a decision gate inside #17.** The local tool catalog and executor
  came first; whether `run`/`review` keep the explicit loop or move to
  LangGraph is still an open decision (#61), and the explicit loop remains the
  default until an ADR says otherwise.
- **#53 precedes the review workflow.** It owns only the safe isolated
  worktree lifecycle; #17 owns review prompting, read-only tools and
  orchestration.
- **#18 is an MCP server implementation.** Keep the official MCP SDK; LangChain
  MCPAdapter is a client-side bridge and does not replace the server.
- **#62 gates automatic work retries.** The connector executes tools upstream;
  rendered text is not authoritative evidence that no side effect occurred.
  *Enforced now: `work` sends the task exactly once and reports an unknown
  state as `incomplete`.*
- **#7, #9 and #10** could be built once the package existed, but the release
  cutover waited for parity.
- **#20 was last**, and has happened. No Rust source or Cargo file was deleted
  before the port was the one that decided the behaviour: the head of this
  branch passes every gate P1–P14, and the gate table names the pytest node
  IDs that decide each of them — every one of them resolves to a test that is
  in this tree. The crate went in one commit, and the reference
  is pinned at the baseline commit, so the cutover is reversible. #61 is still
  owed, as a decision about the Python implementation.

## Parity gates, in one place

A gate is a check, not a feeling. Each one is executable and offline.

| # | Gate | How it is checked | Decided by |
|---|---|---|---|
| P1 | The CLI surface | A test reads `contract.json` → `cli` and asserts the Python CLI has the same commands, flags, defaults and accepted values. |  `tests/python/test_cli_contract.py::test_every_contract_command_exists`, `tests/python/test_cli_contract.py::test_the_cli_has_no_command_the_contract_lacks` |
| P2 | Help and version | `chatgpt-use --version` matches; the help *content* is compared command by command, not byte for byte. |  `tests/python/test_cli_contract.py::test_command_help_is_the_contract_about`, `tests/python/test_cli_contract.py::test_version_matches_the_contract` |
| P3 | The envelopes | The same outcome produces the same envelope shape, the same `status` and the same `error.kind` strings. |  `tests/python/test_contract_envelopes.py::test_the_ask_envelopes_are_the_contract_envelopes`, `tests/python/test_contract_envelopes.py::test_every_contract_error_kind_carries_its_status` |
| P4 | The exit codes | The same status produces the same code, per `contract.json` → `exit_codes.by_status`; `cancel` forces 0 for `cancelled` and `already_finished` in both. |  `tests/python/test_domain.py::test_exit_codes_are_the_contract_exit_codes`, `tests/python/test_cli_contract.py::test_a_usage_error_exits_with_the_reserved_code` |
| P5 | The receipts | The same request id produces the same receipt fields, the same state names and the same "may this id be sent again" rule. |  `tests/python/test_contract_envelopes.py::test_the_receipt_is_the_contract_receipt`, `tests/python/test_receipts_lifecycle.py::test_the_status_shape_is_the_contract_shape` |
| P6 | The failure corpus | Every case marked `automated: true` in `failure-corpus.json` is decided by a passing test, and the corpus names that test — the Rust reference until the port owns the case, the Python tree after. Every case the port owns (sections 1–5) is decided by a test in the Python tree; the name of that test is in the same file, and `tests/python/test_corpus_coverage.py` fails if the name does not resolve to a real test. A case nobody decides names the issue that owns it. *(Completed: all 30 decidable cases are decided by the Python tree; the Rust reference no longer decides anything.)* |  `tests/python/test_corpus_coverage.py::test_every_case_in_scope_is_decided_by_a_test_in_this_tree`, `tests/python/test_failure_corpus.py::test_every_named_python_test_exists` |
| P7 | The delegation packets | The packet schema, the prompts and the verdicts match `contract.json` → `delegation`. |  `tests/python/test_delegation.py::test_the_sample_packet_is_the_contract_packet`, `tests/python/test_delegation.py::test_the_packet_carries_the_contract_fields` |
| P8 | The tools | The catalog, the input schemas, the permission policy and the result shape match `contract.json` → `tools`. |  `tests/python/test_tools.py::test_the_catalog_is_the_contract_catalog`, `tests/python/test_tools.py::test_the_policy_lists_are_the_contract_lists` |
| P9 | The MCP servers | The routes, the JSON-RPC codes, the notifications, the progress and the cancellation match `contract.json` → `mcp`. |  `tests/python/test_mcp_protocol.py::test_the_sdk_client_completes_the_handshake`, `tests/python/test_mcp_remote.py::test_a_tool_result_is_the_mcp_result_of_the_contract`, `tests/python/test_mcp_http_contract.py::test_the_handshake_answers_with_the_version_the_client_asked_for`, `tests/python/test_mcp_http_contract.py::test_a_notification_is_answered_with_no_body` |
| P10 | The Anthropic endpoint | The routes, the status codes, the payloads and the SSE event order match `contract.json` → `serve`. |  `tests/python/test_http_protocol.py::test_the_models_route_answers_with_the_contract_body` |
| P11 | OAuth | The discovery, registration, authorization, token and bearer behavior match `contract.json` → `oauth`. **Passed.** `mcp --auth-mode oauth` serves the discovery documents, dynamic registration, the authorization form and the token endpoint; `tests/python/test_mcp_oauth.py` decides the documents, the code exchange, the replay, the wrong verifier, the wrong password, the bearer check, the body limit of the authorization endpoint, the trust of a forwarding proxy, the resource a token is bound to and the lives of the credentials. |  `tests/python/test_mcp_oauth.py::test_the_authorization_code_becomes_an_access_token`, `tests/python/test_mcp_oauth.py::test_the_discovery_document_is_the_contract_document`, `tests/python/test_mcp_auth_mode.py::test_the_oauth_mode_serves_the_oauth_server`, `tests/python/test_mcp_oauth.py::test_the_authorize_body_over_the_limit_is_refused`, `tests/python/test_mcp_oauth.py::test_a_trusted_proxy_publishes_its_address_behind_a_real_server`, `tests/python/test_mcp_oauth.py::test_a_token_for_another_resource_is_refused`, `tests/python/test_mcp_oauth.py::test_an_expired_authorization_code_is_refused`, `tests/python/test_mcp_oauth.py::test_an_expired_access_token_is_refused`, `tests/python/test_mcp_oauth.py::test_an_expired_refresh_token_is_refused` |
| P12 | The paths and the environment | The state directory, the receipt paths, the lock path, the update-check cache and the environment variables match `contract.json` → `paths` and `environment`. |  `tests/python/test_paths.py::test_every_contract_path_is_the_path_the_tool_uses` |
| P13 | The process and lock behavior | The offline OS integration tests from #5 pass (Linux, the one supported platform). Interoperability with the Rust lock was superseded by #20. |  `tests/python/test_surface_lock.py::test_the_lock_is_free_again_after_the_holder_exits_normally`, `tests/python/test_process_lifecycle.py::test_a_hung_child_times_out_within_the_deadline_plus_the_grace` |
| P14 | Install and upgrade | A clean install and an upgrade work on every declared platform, with the same user-visible contract. |  `tests/python/test_release_script.py::test_the_tags_come_from_the_repository_the_script_runs_in`, `tests/python/test_upgrade.py::test_an_upgrade_installs_the_new_version_and_refreshes_the_skills` |

The Rust binary WAS the reference implementation, and it stayed alive while the
port reached parity, gate by gate. #20 then removed it: **the Python tree is the
reference now**, and the contract files are the frozen record of what it must
keep doing.

One thing has to be said plainly, because the gates above now make it look
contradictory: **the crate was deleted while P11 was still open.** The
sequence was: the removal happened in its own commit, the OAuth gate was
closed later in the same branch, and the head of this branch passes every gate
P1–P14. The condition the removal had — that the Python tree decides what the
reference decided — is checked in the tree by
`tests/python/test_no_rust_crate.py`, and the reference itself is pinned at the
baseline commit, so nothing was lost with the files.

#61 (orchestration) is still an open decision, but it is a decision about the
Python implementation, not a parity gap against the reference: the Rust binary
cannot say whether `run`/`review` should move to LangGraph. What the port never
did is still owed, and is tracked by its own issue rather than by this plan.
The interoperability clauses above (P4's lock, P13's) described a
requirement that only had meaning while two binaries could contend for the same
lock file; with one implementation left they are history, and the lock is
checked against itself by `tests/python/test_surface_lock.py`.

## The gates that were open when the crate was deleted

Two issues were still open when #20 removed the crate: **#53**, the safe
isolated review workspace, and **#62**, the safe work retry policy. #21 names
them as gates that were not closed. They are closed now, and they are closed
the way every other gate here is closed: every acceptance criterion names the
pytest node ID that decides it, and `tests/python/test_cutover_gates.py`
resolves every one of those node IDs in this tree. A criterion that loses its
deciding test fails there, exactly as a parity gate that loses its deciding
test fails in `tests/python/test_no_rust_crate.py`.

### #53 — the safe isolated review workspace

| # | Acceptance criterion | How it is decided | Decided by |
|---|---|---|---|
| 53.1 | The review runs in an isolated detached worktree at the caller's HEAD, and that worktree carries the staged, unstaged and untracked work. | Real git in a temporary repository: the worktree is a detached checkout of HEAD, and all three kinds of change are in it. | `tests/python/test_git_facade.py::test_the_review_still_carries_staged_unstaged_and_untracked_work`, `tests/python/test_git_facade.py::test_the_worktree_carries_tracked_and_untracked_work` |
| 53.2 | The original checkout's index and working tree are unchanged. | The index is compared byte for byte before and after the preparation, and the user's working tree is checked too. | `tests/python/test_git_facade.py::test_preparing_a_review_leaves_the_users_index_byte_identical`, `tests/python/test_git_facade.py::test_the_user_working_tree_is_untouched` |
| 53.3 | A pre-existing path collision is refused, and no existing contents are deleted. | The reservation is forced onto a path that already has contents: the preparation refuses it, and the refusal removes nothing. | `tests/python/test_worktree_gates.py::test_a_colliding_directory_is_refused_and_never_used`, `tests/python/test_workflows.py::test_prepare_never_deletes_a_directory_it_did_not_create` |
| 53.4 | Untracked symlinks, including broken ones, are recreated as links, and the contents of an external target are never copied. | A link out of the repository is skipped, a broken link is carried as a link, and nothing outside the tree reaches the worktree. | `tests/python/test_workflows.py::test_an_untracked_symlink_is_not_dereferenced`, `tests/python/test_worktree_gates.py::test_an_untracked_broken_symlink_is_carried_as_a_link`, `tests/python/test_worktree_gates.py::test_a_symlinked_directory_outside_the_repository_is_not_materialised` |
| 53.5 | Tracked symlinks remain symlinks in the worktree. | A committed link is checked in the worktree with real git. | `tests/python/test_git_facade.py::test_a_tracked_symlink_stays_a_symlink` |
| 53.6 | Symlinked parent components cannot escape the source repository during materialization. | The materialization opens the source one component at a time with `O_NOFOLLOW`, so a path whose ancestor is a link carries nothing. | `tests/python/test_worktree_gates.py::test_a_symlinked_ancestor_cannot_carry_a_file_out_of_the_repository`, `tests/python/test_review_round_seven.py::test_the_no_openat2_fallback_refuses_dotdot_and_symlinked_parents` |
| 53.7 | FIFO, socket and device entries are skipped without being opened or copied. | A FIFO and a unix socket in the working tree: neither is carried, and the preparation does not stall on them. | `tests/python/test_git_facade.py::test_a_fifo_is_skipped_without_being_opened`, `tests/python/test_worktree_gates.py::test_a_socket_entry_is_skipped_without_being_opened` |
| 53.8 | Filenames with spaces, Unicode, tabs and newlines are handled correctly, and the changed-file count is NUL-safe. | Odd names are carried and counted as one change each, and a name with a newline in it does not split the count. | `tests/python/test_worktree_gates.py::test_a_filename_with_spaces_unicode_or_tabs_is_carried_and_counted`, `tests/python/test_git_facade.py::test_a_filename_with_a_newline_is_counted` |
| 53.9 | Binary tracked changes apply correctly. | A binary change is committed and applied into the worktree with real git. | `tests/python/test_git_facade.py::test_a_binary_change_applies` |
| 53.10 | Intent-to-add behavior is verified against real Git, not mocked. | The worktree's own `git diff` and `git status` list the carried untracked file. | `tests/python/test_worktree_gates.py::test_an_untracked_file_is_carried_as_an_intent_to_add` |
| 53.11 | Stale worktree registrations are pruned after a simulated abrupt termination. | A registration whose directory is gone is pruned by the next preparation, and no unrelated directory is touched. | `tests/python/test_worktree_gates.py::test_a_stale_worktree_registration_is_pruned_by_the_next_prepare` |
| 53.12 | Cleanup after a preparation failure, a review failure, an exception and a cancellation is covered. | Each of the four exits removes the worktree, and `--keep` keeps it when it is asked for. | `tests/python/test_git_facade.py::test_prepare_cleans_up_after_its_own_failure`, `tests/python/test_workflows.py::test_review_cleans_up_when_the_channel_fails`, `tests/python/test_worktree_gates.py::test_a_plain_exception_during_the_review_removes_the_worktree`, `tests/python/test_workflows.py::test_a_cancelled_review_removes_the_worktree`, `tests/python/test_workflows.py::test_a_cancelled_review_keeps_the_worktree_when_asked` |
| 53.13 | Repeated cleanup is safe and never removes an unowned path. | Cleanup runs twice over the same workspace, and a cleanup that lands on a path this run did not reserve removes nothing. | `tests/python/test_git_facade.py::test_cleanup_is_idempotent`, `tests/python/test_worktree_gates.py::test_a_colliding_directory_is_refused_and_never_used` |
| 53.14 | Concurrent preparations use distinct worktrees and cannot remove each other's directories. | Two preparations at once get two directories, and cleaning one of them keeps the other. | `tests/python/test_worktree_gates.py::test_two_concurrent_preparations_get_separate_worktrees`, `tests/python/test_git_facade.py::test_a_second_prepare_gets_its_own_directory` |
| 53.15 | Git operations ignore inherited `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE` and related repository-redirection variables. | The redirectors are set in the environment, and the command still runs in the repository it was given. | `tests/python/test_git_facade.py::test_the_facade_removes_inherited_redirectors_rather_than_pinning_them`, `tests/python/test_git_facade.py::test_inherited_git_redirectors_do_not_hijack_a_command` |
| 53.16 | The integration tests use real temporary repositories and run offline on the supported platforms, and the platform-specific symlink cases are capability-gated with explicit reasons. | The gates use real local git and no network. **The platform scope is the project's, not the criterion's:** the package declares one supported platform and CI runs exactly that one, Windows is out of scope, and macOS is the open decision of #68 — so what is left of this criterion's platform list belongs to #68, not to this branch. The two sides are checked against each other, and a capability gate never skips without saying why. | `tests/python/test_worktree_gates.py::test_the_platform_specific_cases_are_gated_with_an_explicit_reason` |
| 53.17 | The application port and the `ReviewWorkspace` structural contract are unchanged, and no Git object leaks across the adapter boundary. | The facade hands back the port's value type and nothing else. | `tests/python/test_git_facade.py::test_no_repo_object_escapes_the_facade` |

### The two findings of the review round 19

| # | Finding | Fix | Decided by |
|---|---|---|---|
| R19.1 | A review that skipped an entry reported `completed`: the omission was in the line the user read, not in the outcome. | The outcome names the entries the worktree did not carry, and the status is `incomplete`. | `tests/python/test_workflows.py::test_a_review_that_skipped_an_entry_does_not_report_completed` |
| R19.2 | A reservation whose ownership marker could not be written left the temporary directory behind, where no cleanup and no pruning could see it. | The directory goes with the failure, and a half-written marker is removed with it. | `tests/python/test_worktree_gates.py::test_a_failed_marker_leaves_no_directory_behind` |

### #62 — the safe work retry policy

| # | Acceptance criterion | How it is decided | Decided by |
|---|---|---|---|
| 62.1 | A thin or hedging final reply alone never triggers an automatic repeated task after a potentially executed connector tool call. | The reply is driven through the workflow: the outcome is `incomplete`, and the task is not sent again. | `tests/python/test_workflows.py::test_a_thin_report_is_never_re_sent`, `tests/python/test_workflows.py::test_no_reply_text_can_confirm_execution` |
| 62.2 | Retries occur only when there is positive, request-correlated evidence that the previous attempt did not execute a tool or side effect. | The connector exposes no such evidence, so the workflow has no retry to gate: a run without correlated evidence is never complete, and a confident report with no recorded call is `incomplete`. | `tests/python/test_workflows.py::test_a_run_is_never_complete_without_correlated_evidence`, `tests/python/test_workflows.py::test_a_confident_report_with_no_recorded_call_is_incomplete` |
| 62.3 | An unknown execution state is surfaced as incomplete/ambiguous, and is not described as a harmless retry. | With the retry path switched off, the outcome is still `incomplete` and says that the state is unknown. | `tests/python/test_workflows.py::test_no_retries_still_reports_an_unknown_state` |
| 62.4 | The implementation does not claim exactly-once execution or reliable tool-call telemetry where the connector exposes neither. | The documentation is scanned for those promises. | `tests/python/test_work_retry_gates.py::test_the_documentation_makes_no_exactly_once_or_telemetry_promise` |
| 62.5 | `--loop` continuation is tested separately from the initial-task retries, and it does not reset the turn bound. | The continuation is a continuation and not a re-send, and the turn budget is not reset by it. | `tests/python/test_work_retry_gates.py::test_the_loop_continuation_is_not_a_task_re_send`, `tests/python/test_work_retry_gates.py::test_the_loop_never_resets_its_turn_budget` |
| 62.6 | Status parsing has deterministic tests for missing, malformed, contradictory and premature `DONE`/`CONTINUE` markers. | A bare marker, an ambiguous or stale marker, a final marker and a confident marker are each decided. | `tests/python/test_workflows.py::test_a_bare_status_marker_is_not_completion`, `tests/python/test_workflows.py::test_an_ambiguous_or_stale_status_marker_is_not_done`, `tests/python/test_workflows.py::test_a_final_done_marker_is_done`, `tests/python/test_workflows.py::test_a_confident_status_done_is_not_completion` |
| 62.7 | The task is not automatically resent after a simulated ambiguous execution. | The simulated ambiguous execution ends the run with one sent task. | `tests/python/test_work_retry_gates.py::test_a_simulated_ambiguous_execution_is_never_re_sent` |
| 62.8 | CLI compatibility and documentation are updated deliberately, with no unbounded retries and no generic retry library. | `--retries` is still accepted, it changes nothing, and the flag is documented as ignored. | `tests/python/test_work_retry_gates.py::test_the_retries_flag_is_accepted_and_changes_nothing`, `tests/python/test_cli_requests.py::test_work_carries_its_arguments_into_the_request` |
## Explicit exclusions

Things this migration deliberately does **not** do. Each one is also classified
in [`MIGRATION.md`](MIGRATION.md), together with the features that are
*experimental* rather than excluded — an experimental feature still ships.

| Excluded | Why |
|---|---|
| **Porting `channel.rs` or `tools.rs` module for module.** | The epic forbids it, and the monoliths are why the boundaries in ADR 0001 exist. The split is by responsibility: process adapter, page adapter, conversation adapter, turn state machine; catalog, filesystem, shell, git, skills, policy. |
| **Any live-ChatGPT test.** | The contract and the corpus are decided offline. A live test would spend the user's quota and depend on the user's browser; neither belongs in CI. |
| **A DI container, a service locator, an event bus, a plugin framework.** | No generic framework without at least two concrete uses. The composition root wires concrete implementations explicitly. |
| **A custom MCP, JSON-RPC, HTTP server, CLI parser or lock primitive.** | The official SDKs and the OS primitives cover them; the contract, not the implementation, is what we own. |
| **Changing the observable contract to make the port easier.** | If the port is harder because the Rust behavior was odd, that is what the contract is for: document it, and propose a breaking change separately. |
| **A new attachment, upload or download path.** | `ask --image` already uploads images and the port keeps that. What is out of scope is *growing* the product: generic file attachments, artifact downloads, a new transport. Corpus cases 6.1–6.3 describe the paths that do not exist. |
| **Changing the concurrency model.** | Global concurrency stays 1. Named sessions select tabs; they do not authorize parallel turns. |
| **Removing the Rust implementation before the port decides the behaviour.** | #20 only, and only after the gates pass: the head of this branch passes P1–P14, each gate names the pytest node IDs that decide it and every one of them resolves to a test in this tree, and the reference stays pinned at the baseline commit. #61 is still owed — as a decision about the Python implementation, which the reference cannot answer. |

## The contract as the handoff

Every implementation issue links to the contract inventory and names the gates
it has to pass:

| Issue | Gates it owns |
|---|---|
| #2, #3, #4, #5, #6 | P13 |
| #8, #9, #10 | — (the gates that run the other gates) |
| #11 | — (the boundary contracts) |
| #12 | P1–P12 as tests exist |
| #14 | P1, P2 |
| #15 | P6 (the decidable corpus cases) |
| #16 | P3, P4, P5, P12 |
| #17 | P8 |
| #61 | P8 (architecture decision and offline loop behavior) |
| #62 | P8 (work retry and completion semantics) |
| #18 | P9, P11 |
| #19 | P10 |
| #32 | P6 (the corpus cases 7.1–7.7) |
| #33 | P6 (the corpus cases 8.1–8.6) |
| #7 | P14 |
| #20 | P1–P10, P12–P14 (the gates that describe reference behaviour) |

## Links

- Contract: [`contract/`](contract/)
- Baseline and dispositions: [`contract/BASELINE.md`](contract/BASELINE.md)
- Feature register: [`MIGRATION.md`](MIGRATION.md)
- ADR: [`adr/0001-python-migration.md`](adr/0001-python-migration.md)
- Boundary map and resource ownership: [`architecture.md`](architecture.md)
- The test suite: [`testing.md`](testing.md)
- Browser ownership, the surface lock and cancellation: [`browser-ownership.md`](browser-ownership.md)
- Failure corpus: [`failure-semantics-corpus.md`](failure-semantics-corpus.md)
- Parent epic: #21
