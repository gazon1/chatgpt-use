# The test suite

What the Python tree proves, how to run it, and what it does not prove yet.

The rules are not negotiable: **no test reaches chatgpt.com, a real Chrome,
the user's profile or a live chrome-use session.** A full page load is about
45 backend requests against the user's own account, and the account throttles
by request count. Everything below is offline, deterministic and checked in.

## Running it

```bash
mise run setup     # mise install + uv sync --locked
mise run check     # the whole gate: ruff, ty, pytest, import-linter, typos, …
mise run test      # pytest only
mise run test-order  # pytest under each recorded seed (the orders CI runs)
mise run test-os   # the OS-level process and lock tests only
mise run coverage  # pytest with the branch coverage report
mise run mutation  # the mutation tests (opt-in, slow)
mise run test-dom  # the page probes against the DOM fixtures (node + npm)
```

`mise run check` is the canonical developer gate, and it is the job CI runs as
`python-check`: a green local gate is a green CI gate. CI runs one thing
more — the suite under the two other recorded seeds (issue #58) — and
`mise run test-order` is how a developer reproduces every order CI runs.
So "a green local run is a green CI run" is true of the gate, and the extra
orders are one command away, not four minutes of CI.

CI runs the suite on Linux with the minimum supported Python (3.12) — the
platform and the version the classifiers claim, and the ones
`tests/python/test_platform_claims.py` holds together. A matrix of every OS
and every Python version would claim support nobody tested, and it cost more
time than it found. The full suite runs in ONE job (`python-check`); the
other jobs are the gates that need an environment of their own: the
instrumented coverage run, the DOM harness, the wheel smoke test and the
floor of the MCP SDK range (issue #59).

## The order of the tests

The suite runs in a shuffled order: `pytest-randomly` (pinned to 5.1.0 in
`uv.lock`) reorders the tests and prints the seed it used, so a failure
replays with

```bash
uv run --locked pytest --randomly-seed=<seed>
```

The recorded seeds are **1, 2 and 3**. `mise run test-order` runs the suite
under each of them, and CI runs the same three, so the seed of every run is
in the log. A test that only passed because of the order it ran in passed by
luck: the shuffle is how that luck was found.

The order is only half of it. Five things make a test independent of its
neighbours:

| What | Who owns it |
|---|---|
| the `GIT_*` variables of the caller | the session fixture `_the_caller_repository_is_not_ours` removes them before the first test — the pre-push gate is a git hook, and a hook exports `GIT_DIR`, which makes `git` answer about the caller's repository instead of the directory it was given (issue #42) |
| the cwd, the environment, the signal handlers | the autouse fixture `_the_process_global_state_is_restored` puts them back when the test ends, whether it passed or failed |
| the children a test started | the `child` fixture closes their pipes, stops them and reaps them |
| the files a test wrote | `tmp_path`, and `monkeypatch` for the environment |
| the directories the review worktree reserves | their name carries the pid of the process that made them, so two suites running at once — two worktrees of this repository on one machine — do not see each other's directories |

`tests/python/test_test_isolation.py` holds both properties down: it fails
if the suite inherits a `GIT_*`, and it fails if the global state is not put
back after a failing test.

### Why xdist is still off

`pytest-xdist` was measured, not guessed: on a busy sixteen-core machine the
serial suite takes ~240s and `-n 4` takes 64–77s over the three seeds, all
green. The ratio is about 3.5×; the absolute numbers belong to the machine,
not to the suite. It is still not the default, because a green parallel run
is evidence that the shared resources did not collide, not a proof that they
cannot:

* the surface lock follows `$HOME`, so two workers share one lock file;
* the socket tests bind real ports;
* the process tests spawn real executables and wait for their markers.

Until each of those is proven isolated per worker, the suite runs serially
and in a recorded order. `pytest-rerunfailures` is not used either: a test
that fails is a failure, not a flake to be retried until it is green.

## The pytest policy

Every option of `[tool.pytest.ini_options]` is deliberate, and none of them
is a default that nobody thought about (issue #55):

| Option | Why |
|---|---|
| `--strict-config` | A wrong ini option is a bug in the gate, not a warning: pytest refuses to start. |
| `--strict-markers` | A marker nobody registered is a typo in a test, and it is caught at the test, not in a report nobody reads. |
| `-ra` | The summary shows what was skipped and why, so a skipped test is never mistaken for a passed one. |
| `xfail_strict = true` | An xfail that passes is a hole in the gate: it fails the suite instead of disappearing. |
| `filterwarnings = ["error"]` | A warning is a defect the suite found. There is no list of tolerated warnings: every warning the suite raises today is **fixed**, not ignored. |
| `timeout = 60` | A test that hangs is a failed test, not a cancelled job. |
| `timeout_method = "signal"` | SIGALRM, so the timeout is the test's own and not a thread that has to be killed. |

The timeout is **evidence-based**: the slowest test in the tree measures 8.1s
(`test_turn_state_machine.py::test_a_cancel_between_the_second_and_third_rung_stops_the_ladder`),
so 60s is seven times the worst case — enough headroom for a loaded machine,
low enough that a hang is a failure within a minute. It is overridable
without touching the file:

```bash
uv run --locked pytest --timeout=300        # a slower machine
PYTEST_TIMEOUT=300 uv run --locked pytest   # the same, from the environment
```

The markers are the three the tree actually uses — a marker nobody applies is
a marker nobody maintains:

| Marker | The modules |
|---|---|
| `os` | `test_process_lifecycle.py`, `test_surface_lock.py`, `test_process_output.py`, the two subprocess tests in `test_throttle.py`, and one test each in `test_channel.py` and `test_serve.py` — real child processes, a real cross-process lock |
| `dom` | `test_dom_fixtures.py`, `test_dom_probes.py` — the page probes against the DOM fixtures |
| `contract` | `test_cli_contract.py`, `test_contract_envelopes.py`, `test_protocol_contract.py`, `test_contract_coverage.py` — the frozen contract |

```bash
uv run --locked pytest -m "not os"   # the suite without the OS integration
```

The `os` marker is a claim about a test, so a test that spawns a real child
process carries it. `mise run test-os` runs exactly the marked tests
(`pytest -m os`), so the marker — not a file list — decides what the
offline OS contract covers.

The strict warning policy found a defect in the package: the drain readers of
`src/chatgpt_use/adapters/process/output.py` were left open when the pipe was
held, and the process warned about it on the way out. It is fixed at the
source — the readers are closed there, not silenced in the tests.

The shared process library lives in its own repository (`gazon1/pgroups`,
ADR 0011), and it has its own contract suite and its own gate: the tests
that start a real child process carry the `os` marker there as well, the
rest are unit and packaging tests, and its wheel is built and installed
outside that checkout, so the package is proved to work without either
consumer. This repository's gate does not reach into it any more, and it
does not have to: the library is gated where it lives.

## The coverage baseline

The coverage of the package is measured, not asserted (issue #55). The
baseline was **measured before any threshold was set**: branch coverage on,
`src/chatgpt_use` as the source, the untouched tree, 1699 tests —

```
TOTAL   8966 statements   882 missing   2508 branches   363 partial   88%
```

90% of the lines and 80% of the branches, over 79 files. So the floor in
`[tool.coverage.report]` is **85** — below the measured number, so a change
cannot lower the coverage without failing the run, and clearly below it,
because the floor is a floor and not a target: the next baseline is the
target.

The source is the package **in this tree**. The import contract test copies
the package into a temporary directory and breaks its edges there; that copy
is a fixture, and a first measurement that counted it reported half the real
coverage (44%): the copy's statements were counted twice and none of them
were covered. The source is the tree, so the copy is not in the report.

```bash
mise run coverage    # pytest with the term, XML and HTML reports
```

The report lands in `build/coverage/coverage.xml` and `build/coverage/html`.

The contract is explicit: **85% is a mandatory floor of the project, not a
diagnostic.** It is enforced in CI by the `coverage` job, which runs
`mise run coverage` and fails the merge below the floor. The developer gate
`mise run check` runs the suite **plain** — it is not slowed by measuring,
and it is not slowed by failing on a coverage number — so coverage is a task
of its own, not an `--cov` in `addopts`. The two are separate on purpose:
the fast gate says "the code works", the coverage job says "the code is
still covered".

## The layers

| Layer | What it proves | Where |
|---|---|---|
| Golden contract | The CLI tree, the flags, the defaults, the accepted values, the exit codes, the envelope shape, the receipt on disk. | `tests/python/test_cli_contract.py`, `test_cli_requests.py`, `test_contract_envelopes.py` |
| Unit | The parsers, the schema validation, the request defaults, the error taxonomy, the path rules, the receipt lifecycle rules. | `test_domain.py`, `test_request_defaults.py`, `test_paths.py` |
| Property | The invariants that must hold for every value: a request id is a file name, a kind is a status and an exit code, a receipt keeps its own fields, a protocol payload survives the JSON round trip and a malformed one is refused, no submitted request is ever sent again, and an answer is extracted out of prose, a fence or a whole reply. | `test_property_domain.py`, `test_property_lifecycle.py`, `test_property_extraction.py` |
| Adapter | The `chrome-use` subprocess against a fake executable, the temporary profiles and receipt directories. | `test_process_lifecycle.py`, `test_dom_probes.py` |
| DOM fixtures | The page probes really run against the DOM fixtures of each known renderer (78 assertions, node + jsdom, in CI as its own job). | `scripts/check-dom.sh` (`mise run test-dom`) |
| Process integration | Real child processes, a real cross-process lock, the timeout, the cancellation and the reaping. | `test_process_lifecycle.py`, `test_surface_lock.py` |
| Public boundary | The browser-lifecycle guarantees seen from the public ask path — the application, the channel and the CLI: a lock that cannot be taken never reaches the browser, a real contention is `busy`, the submission evidence survives the boundary (a cancel *during* the Enter is `unknown`, never `no`), the lock is released on every path, the cleanup touches only the child this invocation started, and the CLI prints the envelope and the diagnostic that agree. | `test_browser_boundary.py` |
| Protocol | The wire itself: the MCP server is driven by the official SDK client over stdio, the Anthropic-compatible endpoint by a real HTTP client. The shapes, the codes, the tool results, the message and the SSE event order are the contract's. | `test_mcp_protocol.py`, `test_http_protocol.py`, `test_protocol_contract.py`, `test_protocol_gate.py` |
| Failure corpus | Every case of the corpus says who decides it, and the name is real. | `test_failure_corpus.py` |
| Architecture | The layer map and the import direction. | `test_architecture.py`, `lint-imports` |
| Contract coverage | Every part of `docs/contract/contract.json` is either decided by a test or owned by an issue. | `test_contract_coverage.py` |

The property tests use [Hypothesis](https://hypothesis.readthedocs.io): they
generate the inputs and shrink the counterexample, so a rule is checked for
every value rather than for the three a test author thought of.

The async tests do not need a plugin: they call `asyncio.run` themselves, so
the suite stays backend-agnostic.

## The test helpers

Every helper in the tree was looked at, and each one got one of three
answers (issue #56). The rule behind the answers:

* a **shared factory** — one that more than one module needs — lives in
  `tests/python/conftest.py`;
* a helper that belongs to **one adapter, one protocol or one page** stays
  in the module that tests it: a conftest that grows a fixture per feature
  is a service locator nobody can navigate;
* there is **no framework** around the fixtures: no autouse maze, no
  dependency injection, no base class. A fixture is a function, a parameter
  is a parameter.

| Helper | Where it was | Answer |
|---|---|---|
| `_test_names` | five modules (`test_contract_coverage`, `test_corpus_coverage`, `test_cutover_gates`, `test_failure_corpus`, `test_no_rust_crate`) | **removed** — the same AST walk in five files became the `test_names` fixture |
| `_wait_for_file` | `test_process_lifecycle`, `test_surface_lock` | **removed** — the same bounded poll became the `wait_for_file` fixture |
| `store` (a local fixture) | `test_receipts_lifecycle`, `test_review_round_eleven`, `test_review_round_twelve` | **removed** — the three copies became the `store` fixture |
| `subprocess.Popen(...)` | `test_process_lifecycle`, `test_surface_lock`, `test_throttle`, `test_receipts_lifecycle`, `test_serve`, `test_channel` | **removed** — the pipes are closed by the `child` fixture, so a child nobody reads cannot warn on the way out |
| `git(...)` (a local closure) | `test_git_facade`, `test_fifth_review`, `test_review_round_six`, `test_tools` | **removed** — four copies of the same closure became the `git` fixture, which also scrubs `GIT_*` |
| `_Transport` | `test_mcp_protocol` | **kept** — it is the MCP SDK's own transport, and only that module speaks the protocol |
| the fake page, the fake channel, the fake holder | `test_page`, `test_channel`, `test_surface_lock` | **kept** — each stands in for one adapter and belongs to it |
| `_outcome`, `_root`, `_cli_commands` | `test_contract_envelopes`, `test_cli_contract` | **kept** — each is a view of one section of the contract |
| the `_test_functions` / `_reachable` walk of the test tree | `test_protocol_gate` | **kept** — it reads the test tree for the protocol gate, and no other module does |

The fixtures that are shared, all of them function-scoped except the one
that has to be:

| Fixture | What it is |
|---|---|
| `_the_caller_repository_is_not_ours` | session-scoped and autouse: it removes every `GIT_*` variable from the environment, so a `git init` in a test cannot re-initialize the caller's repository |
| `_the_process_global_state_is_restored` | function-scoped and autouse: it puts the cwd, the environment and the signal handlers back when the test ends, so a test that fails before its last line does not hand the next one a state nobody wrote |
| `git` | `git` without the caller's `GIT_*` |
| `store` | the receipt store, over a temporary home (`tmp_path`) |
| `test_names` | the names of the test functions a file declares |
| `wait_for_file` | a bounded wait for a marker file — a poll with a deadline, never a sleep and a hope |
| `child` | a child process whose pipes are closed, and that is stopped and reaped, when the test ends |

The cleanup the fixtures do is pytest's: `tmp_path` and `monkeypatch` remove
the need for a `finally` that forgets a path, and `capsys` removes the need
for one that closes a stream by hand.

The independent cases became parameters. In `test_domain.py` four loops that
checked one case after another are now `@pytest.mark.parametrize`, with the
case in the test id:

* `test_every_contract_kind_has_its_status` — one parameter per contract
  error kind;
* `test_the_channel_defaults_are_shared_with_the_cli` — one parameter per
  default, and the CLI half of it became
  `test_the_cli_defaults_are_the_channel_defaults`, one parameter per
  command and flag;
* `test_the_reported_states_are_the_contract_states` — one parameter per row
  of the contract's table;
* `test_a_reply_is_an_outcome_not_a_state` — one parameter per outcome.

The Hypothesis loops were left alone: they generate their own cases, and a
parameter would only fix the number of them. Typer's `CliRunner` was already
in use where a CLI is driven (`test_cli_contract.py`, `test_cli_requests.py`,
`test_mcp_auth_mode.py`, `test_work_retry_gates.py`,
`test_receipts_lifecycle.py`), so no hand-written harness was there to
replace.

## The properties

A property states a rule that must hold for **every** value, and Hypothesis
generates the values and shrinks the counterexample. Each property here
states one invariant, and the invariant names the function it is about
(issue #57):

| Property | The invariant | The function |
|---|---|---|
| `test_a_reply_that_is_one_json_value_yields_that_value` | the whole reply is the answer | `extract_value` |
| `test_a_fenced_answer_is_extracted` | a fenced block is the answer | `extract_value` |
| `test_an_answer_in_prose_is_extracted` | a structure in prose is the answer | `extract_value` |
| `test_a_reply_without_json_is_refused` | no value is invented out of prose | `extract_value` |
| `test_a_schema_accepts_the_same_value_after_the_json_round_trip` | the validator's answer does not depend on the encoding | `load_schema`, `Schema.accepts` |
| `ReceiptLifecycle` | a request that reached ChatGPT is never sent again | `may_send`, `merge_submitted` |
| `ReceiptLifecycle` | only `failed` + `no` frees the id | `may_send` |
| `ReceiptLifecycle` | a receipt that is over is never rewritten | `can_transition`, `can_close` |
| `ReceiptLifecycle` | the state a receipt reports is one the contract names | `reported_state` |
| `ReceiptLifecycle` | a reply is an outcome, never a state | `has_reply` |
| `ReceiptLifecycle` | a cancelled request is never recovered | `recoverable`, `TERMINAL_OUTCOMES` |

### The state machine

`hypothesis.stateful.RuleBasedStateMachine` was **adopted**, for the receipt
lifecycle. The properties that were there before it walk a *list of steps*;
the machine walks the **events** of a request — the prompt is sent, the
request fails, an answer arrives late, the request is cancelled — in any
order, and checks the rules after every one of them. The rules are explicit:

| Rule | What it does |
|---|---|
| `the_prompt_is_sent` | `accepted → submitted`, and the submission is merged to `yes` |
| `the_request_fails` | `→ failed` |
| `the_channel_reports` | merges an observed submission into the receipt |
| `an_answer_arrives` | `→ completed`: the answer closes the receipt, and nothing rewrites it afterwards |
| `the_request_is_cancelled` | `→ failed`, and the end is confirmed |
| `the_late_answer_recovers_the_request` | the recovery: a failed request that was waiting for an answer is finished by it |

Every rule is guarded by the lifecycle **written out in the test
file**, not by the domain's own rule: a property that asks the code under
test whether a step is allowed proves nothing about it. The package's
helpers are checked against that table instead — `can_transition` and
`can_close` must allow exactly the steps the contract allows, and
`recoverable` must agree with the recovery rule. That is where a
regression like `completed → failed` shows up: the machine walks on
using its own table, and the invariant fails on the code it checks.

The **bounded CI profile**: `tests/python/conftest.py` registers a `ci`
profile — a fixed number of examples and no deadline — and loads it when
`CI` is set. A CI run therefore does not depend on how fast the machine is,
and a local run keeps Hypothesis' own profile, where the deadline is the
signal that a property got slow.

When a property finds a bug, the bug becomes a **deterministic** test: the
counterexample is written down as a normal test, so the failure is readable
and stays readable after the property is changed.

## The invariants that are the contract

These tables are the contract of the package, not a list of nice-to-have
behaviors: every row is checked by a named test, and a change that breaks a
row breaks the suite. They are written down here so that the next change
knows what it must not break.

### Receipt lifecycle

| Invariant | What it means | Where it is checked |
|---|---|---|
| a submitted request is never sent again | `may_send` is false for `submitted=yes` and for `submitted=unknown` | `test_property_lifecycle.py` — `ReceiptLifecycle` |
| only `failed` + `submitted=no` frees the request id | the id is released only when nothing may have reached ChatGPT | `ReceiptLifecycle` |
| a finished receipt is never rewritten | no transition leaves `completed` | `ReceiptLifecycle` |
| an answer ends the request | the answer closes the receipt, so no cancel or failure rewrites it | `ReceiptLifecycle` |
| a reply is only held by a closed receipt | a receipt that records a reply is `completed` | `ReceiptLifecycle` |
| `failed` is recovered only under the allowed conditions | a late answer finishes a request that was waiting for one | `ReceiptLifecycle` |
| a cancelled request is never recovered | `recoverable` is false after a confirmed cancellation | `ReceiptLifecycle` |
| a reply is an outcome, never a state | `has_reply` and `reported_state` | `ReceiptLifecycle` |
| the states are the ones the contract names | `docs/contract/contract.json` → `receipts.states` | `ReceiptLifecycle` |

The rules are written out in the test file, not taken from the code under
test: a property that asks the code whether a step is allowed proves nothing
about it.

### Process output lifecycle

| Invariant | What it means | Where it is checked |
|---|---|---|
| every subprocess we start is reaped | the child of a run does not outlive it | `test_process_lifecycle.py` — `test_a_child_that_ignores_terminate_is_killed_and_reaped` |
| a timeout or a cancel stops the tree the run owns | and nothing else | `test_the_deadline_is_reported_as_a_timeout_not_as_an_exit_code`, `test_a_cancel_during_the_run_stops_the_child`, `test_the_cleanup_stops_our_child_and_leaves_its_descendant_alone` |
| a descendant that holds the pipe never blocks the runner for ever | the run ends `pipe_held`, inside the grace | `test_a_grandchild_holding_the_pipe_does_not_hang_the_runner` |
| a descendant that escapes the process group does not block it either | and it leaves no process behind | `test_a_descendant_that_leaves_the_process_group_does_not_hang_the_runner` |
| the reader ends after the stop | no drain thread outlives the run | `test_closing_a_reader_that_is_waiting_in_poll_ends_it` |
| the stream is closed by the reader that owns it | `stream.closed`, at a moment we know | `test_the_reader_closes_the_pipe_it_read` |
| `close()` never blocks on the reader's lock | not while the reader waits, not while it ends | `test_closing_a_reader_that_is_waiting_in_poll_ends_it`, `test_closing_a_reader_that_is_ending_after_an_eof_is_safe` |
| the capture never exceeds the byte cap | per stream, in bytes | `test_the_cap_is_reported_as_a_cap_and_the_text_is_a_prefix`, `test_the_cap_counts_bytes_not_characters` |
| an incomplete output is never passed off as a complete one | `End` says what happened, `truncated` says that the text is a prefix | `test_a_grandchild_holding_the_pipe_does_not_hang_the_runner` (`End.pipe_held`) |
| the end tells exit, timeout, cancel, cap and pipe-held apart | five outcomes, none derivable from another | one test per `End` in `test_process_output.py` |

The reader **polls** the descriptor instead of blocking in a read: the
blocking read is what the rows above are written against, and it is what
leaves a thread and a descriptor behind when a descendant keeps the pipe.

### Extraction and schema

| Invariant | Where it is checked |
|---|---|
| a whole JSON reply yields that value | `test_property_extraction.py` — `test_a_reply_that_is_one_json_value_yields_that_value` |
| a fenced JSON block yields that value | `test_a_fenced_answer_is_extracted` |
| JSON inside prose yields that value | `test_an_answer_in_prose_is_extracted` |
| no JSON is never a made-up value | `test_a_reply_without_json_is_refused` |
| a valid value stays valid over the JSON round trip | `test_a_schema_accepts_the_value_it_describes` |
| an invalid value does not become valid over the round trip | `test_a_schema_accepts_the_same_value_after_the_json_round_trip` |
| the properties draw from both sides of the schema | `SCHEMA_VALUE` and `REJECTED_VALUE` |

## The failure corpus

`docs/failure-semantics-corpus.md` states what must happen and what must
never happen. `docs/contract/failure-corpus.json` is that file as data.

It used to be GENERATED from the markdown by `src/contract/corpus.rs`, so the
two could not disagree. The generator went with the Rust tree, so the JSON is
now maintained by hand beside the markdown — and what keeps them together is
the test, not a generator: `tests/python/test_failure_corpus.py` reads the
JSON and fails on a case whose decider does not exist, on a case that claims to
be automated without a test, and on a case that names an issue the migration
plan does not know. Editing the markdown without the JSON is therefore a test
failure, which is the guarantee the generator used to provide.

Every case says who decides it, and `tests/python/test_failure_corpus.py`
checks that the name is real:

- a case a test decides names that test (`python_test`, the way pytest
  addresses it: `file.py::test_name`). The `test` field held the Rust
  reference's address while the reference existed; nothing uses it now, and a
  case that sets only it fails the corpus check;
- a case nobody decides yet names the issue that owns it (`owner`), and that
  issue is one the migration plan knows;
- a case may never claim to be automated without a test that exists.

The corpus has 33 cases: the twenty original ones, and the thirteen recovery
cases issue #12 asks for — the browser/page recovery (7.1–7.7, owned by #32)
and the oversized prompt recovery (8.1–8.6, owned by #33). Those thirteen are
**not decided yet**: the policies that decide them land with #32 and #33, and
until then they are honestly listed as unverified.

The gate for that is executable: when a recovery policy lands — as a module
of the package — the corpus cases **that policy** covers have to name a test
that decides them, or `test_failure_corpus.py` fails. A case cannot fall
through the cracks between the corpus and the suite.

The two policies are gated separately, because they are owned separately:
#32 landing requires the cases 7.1–7.7 to be decided, and #33 landing requires
the cases 8.1–8.6 — neither obliges the other. The gate recognizes a policy
by its module name (`*recovery*`, `*reattach*` → #32; `*reduction*`,
`*oversized*` → #33), so an implementation that lands under one of those
names cannot slip through.

All 30 decidable cases are decided by the Python tree. They used to be split
between the two implementations — the turn state machine took the last of them
over with #15, which was the parity gate P6 — and with the reference gone the
split is not a thing the corpus can express any more.

## The protocol layer

Issue #12 asks for protocol-level tests of the MCP and the HTTP adapters. The
criterion is **closed**: both protocol layers are in the tree, and both are
driven by a real client.

- `src/chatgpt_use/adapters/mcp/server.py` is the MCP server on stdio: it runs
  on the **official MCP SDK** (`mcp`, the low-level `Server`), so the
  handshake, the dispatch, the cancellation and the error codes are the SDK's
  (ADR 0001). What stays in the adapter is what the contract fixes and the SDK
  does not have: the tool catalog with its argument schemas, the three
  protocol versions the server speaks, and the stdio framing that answers a
  line that is not JSON with the contract's parse error. The arguments of the
  tools are **Pydantic models**, and they are the single source both for the
  advertised schema and for the validation: the server cannot advertise a
  constraint it does not enforce. The models are **strict** — the types of the
  catalog are the types the server accepts, so a `"timeout_secs": "30"` is a
  bad request and not a string the runner has to guess about. What the runner
  receives is the **validated** arguments (`exclude_unset`, so an argument the
  caller left out is not there and one it sent as null is).
  `tests/python/test_mcp_protocol.py` drives it with the **official MCP SDK
  client** (`stdio_client` + `ClientSession`) over a subprocess, and with raw
  JSON-RPC for the cases the SDK cannot send (a parse error, a notification,
  an unknown method, a progress token, a cancellation — the last one through
  the real `serve_stdio` transport). The handshake, the tool catalog, the tool
  result and the invalid-params error are compared with `contract.json` →
  `mcp.stdio_server` itself, field by field.
- `src/chatgpt_use/adapters/http/app.py` is the Anthropic-compatible
  endpoint: a plain ASGI application with `GET /v1/models` and
  `POST /v1/messages`, the message and the error bodies, and the SSE stream.
  The endpoint is four small modules: `app` (the routes and the assembly of
  the Litestar application), `transport` (the HTTP itself — the body limit and
  its deadline, the bearer check, the disconnect, the error bodies),
  `anthropic` (the request and response mapping) and `tool_protocol` (the text
  tool protocol). There is no middleware framework and no class per function.
  The body is validated with **Pydantic** (ADR 0001): a request whose model,
  messages or content do not fit the contract is a 400 with the contract's
  `invalid_request_error` body, and the turn is not started. The models are
  **strict** — the types of the wire are the types the endpoint accepts, so
  `"stream": "true"` is a bad request; the unknown fields are still ignored,
  as the contract says.
  `tests/python/test_http_protocol.py` drives it with **`httpx`** and compares
  the answers with `contract.json` → `serve`, the SSE body event by event.
  The prompt keeps the **roles** of the messages, so a multi-turn request
  stays a transcript: the answer of the assistant and the next instruction
  of the user are not the same kind of text. A body above
  `MAX_BODY_BYTES` is a 400 instead of a buffer that grows: the endpoint
  reads what it accepts and refuses the rest. The read also has a **deadline**
  (`BODY_READ_TIMEOUT`): a client that opens a connection and never finishes
  its body is refused with a **408** and the turn never starts, so it cannot
  hold one of the few concurrency slots for as long as it likes. The two
  halves of the endpoint's traffic are checked apart: the protocol tests
  (`test_http_protocol.py`) cover the bodies, and the socket tests
  (`test_serve.py`) cover a body that never arrives and a caller that hangs
  up.
  A request with tools carries the **text tool protocol** — the catalog with
  the input schema of every tool and the rules of the call
  (`src/chatgpt_use/adapters/http/tool_protocol.py`, the port of
  `src/protocol.rs`) — not only the names of the tools: the model cannot call
  a tool whose arguments it cannot see.

What is behind the wire is not here: the tool runner answers with the
envelope of a port that has no browser channel yet, and the endpoint's turn
answers with a fixed reply. The channel lands with #15, the MCP HTTP server
with #18, and the full endpoint with #19 — the protocol tests above stay
valid when those replace the stubs.

`test_protocol_contract.py` pins the wire shapes as data (the contract
against itself), which is what the protocol tests are compared with.

`test_protocol_gate.py` is the mandatory gate that keeps it that way. An
adapter with an implementation and no protocol-level test is the one state it
forbids: the MCP adapter needs `test_mcp_protocol.py`, the HTTP adapter needs
`test_http_protocol.py`. The gate reads the candidate module, not its name:
the test has to **import** the adapter, **use** what it imports inside a
test, and drive it through the client the issue names — the official MCP SDK
for MCP, `httpx` for HTTP — and to **use and call** that client too. A
placeholder that only mentions the adapter in a string or a comment, or
imports the client and never calls it, does not satisfy the gate — and neither
does a call in a helper the test never reaches.

## The contract map

`docs/contract/contract.json` is the inventory of the whole public contract.
`tests/python/test_contract_coverage.py` holds the map of it: every part is
either **decided** (a test in this tree decides it, and the map names that
test) or **owned** (a command that has not been ported yet decides it, and the
map names the issue). The map is a test itself, so a new part of the contract
fails the suite until someone says who decides it.

The map is not a list of file names: a decided part names the tests that
decide it the way pytest addresses them — `test_paths.py::test_the_state_dir_...`.
The suite checks that every one of those tests exists, so deleting or renaming
a test fails the coverage map instead of leaving it to claim a coverage that
is gone. An owned part has to name an issue the migration plan knows.

## The import edges

`tests/python/test_import_contracts.py` checks the other direction: that the
boundaries of [the map](architecture.md) are really enforced. It breaks each
edge of the boundary table on purpose — in a copy of the package, never in the
tree — and expects the contract that names it to break. A boundary that
nothing breaks is a boundary that is not enforced.

`tests/python/test_layer_dependencies.py` writes the same map as an
**allowlist** — for every layer, the layers it may depend on — and checks it
against the import graph of the tree (`grimp`, the graph `import-linter`
reads). A layer that depends on something the map does not allow fails, and a
new module at the root of the package is a layer of its own until the map
names it. The same test checks that the forbidden lists of `pyproject.toml`
cover every layer the allowlist does not allow: the lists cannot fall behind
the map.

## The DOM harness

The harness runs both probe sets against the same fixtures: the checked-in
baseline (`scripts/probe-js`, the probes the retired Rust reference produced)
and the port's own, dumped from the tree (`scripts/dump_probe_js.py`). Both
sets are files in the tree, so the harness needs node and nothing else:

```bash
mise run test-dom
```

The harness is **not** part of `mise run check` — it needs node, and the
Python gate must stay runnable without it. It is a CI job of its own
(`dom-fixtures`), so the 78 fixture assertions protect the merge: a probe
that breaks its behavior fails CI, not just a local run.

The dependencies are pinned: `scripts/dom/package.json` and
`scripts/dom/package-lock.json` hold the exact jsdom tree, and the harness
installs it with `npm ci`. The installed tree is reused only while it still
matches the lockfile (the harness stamps the hash of the lockfile), so a
changed dependency file is reinstalled instead of silently ignored. The node
version is pinned by `mise.toml`.

`tests/python/test_dom_probes.py` guards the set of probes in both
directions: a probe the harness runs must be checked in, and a checked-in
probe must be run by the harness — otherwise it is a probe nobody tests.

`scripts/update-probes.sh` used to refresh the checked-in copies from the Rust
source of truth, and was the only step that needed cargo. It went away with the
Rust tree; the port's probes live in `src/chatgpt_use/adapters/browser/`, and
`scripts/probe-js` is now the pinned baseline rather than a generated copy.

`tests/python/test_dom_fixtures.py` is the Python side of the same gate: the
port's probes must be the baseline's, byte for byte, and the probes the port
does not have yet are a declared list — the file and model pickers and the
upload tiles — so the gap cannot grow or be forgotten by accident.
With no generator behind the baseline any more, this comparison is the only
thing stopping a probe being rewritten "for clarity" and quietly changing what
the browser does.

## Mutation testing

Mutation testing asks a different question: *would the tests notice if the
code were wrong?* It mutates the code (a comparison turns into its opposite,
a constant changes) and checks that a test fails.

It is **opt-in and scheduled**, never part of `mise run check`: it is slow
(it runs the selected tests once per mutant), and its result is a review, not
a gate.

```bash
mise run mutation       # the campaign
uv run mutmut results   # what survived
```

The campaign is configured in `pyproject.toml` → `[tool.mutmut]`: it mutates
`src/chatgpt_use/domain` only — the pure, high-risk logic: the error
taxonomy, the exit codes, the receipt's own fields and the receipt lifecycle
rules — and it runs the domain, property and contract tests against the
mutants. It moves to the turn state machine when that state machine exists
(#15).

The current campaign kills every mutant but one, and that one changes the
accepted request-id alphabet to a set that accepts exactly the same ids — an
equivalent mutant, not a hole in the tests.

## What the suite does not prove yet

- The MCP HTTP server is proven by `tests/python/test_mcp_remote.py`
  (the routes, the token modes and the unauthorized body) and by
  `tests/python/test_mcp_oauth.py` (the discovery documents, the registration,
  the authorization form, the code exchange and the bearer check), both over a
  real socket. What is still unproven is the HTTP server under a public
  tunnel: no client has ever reached it from another machine.
- When the stdio input ends, a call that is still running is cancelled and
  gets no answer, and the transport does not drain it. The Rust reference
  behaves the same, and the contract does not name the case; a client that
  wants the answer has to read it before it closes the input.
- The protocol layers have no browser channel behind them: the MCP tool
  runner answers `unavailable`, and the endpoint's turn answers a fixed
  reply. What the channel does is #15's business and is not proven here.
- A parent that is killed outright — a SIGKILL, or a Windows `TerminateProcess`
  — runs no in-process cleanup, so the child is left behind on every
  platform ([`browser-ownership.md`](browser-ownership.md) §1.2). The suite
  proves the stops the parent can observe (SIGTERM, Ctrl-C); the ones it
  cannot observe are not proved and are not claimed.
- The public boundary is the application, the channel and the CLI, driven
  against a fake `chrome-use` binary: the process layer is real, ChatGPT is
  not. The CLI's own rendering of the outcome — the envelope on stdout and
  the one diagnostic line on stderr — is proven there and by the contract
  tests; nothing about the live page is.
- The browser-facing behavior is proven against fixtures and the pure
  decision functions only. If something can only be confirmed live, it stays
  marked unverified — nobody runs it against the user's account.
- The chat-loading panel's own **Retry** is proven against jsdom fixtures
  only. The real panel's markup — where the message sits, and which control
  belongs to it — has no permitted snapshot in the tree, so the selector is
  **not** production-verified. The fixtures cover what a user would call
  invisible (collapsed, `opacity: 0`, off-screen, disabled, ambiguous, and a
  control the page hides behind a transparent, hidden or clipped ancestor), but
  a panel that is shaped differently on the live page is not covered by them.
- Whether a click would land on the Retry is now the browser's own answer:
  the probe asks `document.elementFromPoint` at the control's centre and
  refuses anything else. The fixtures emulate that answer (jsdom has no hit
  testing), so what is proven is the *rule* — a covered, half-clipped or
  untestable control is not pressed — and not the live page's layout.
- The number of page reads is asserted, not assumed: the recovery tests count
  the `state()` and `chat_loading()` calls of the fake page, so a decision
  that costs one read, a recovery that worked and reads the page no more
  than it has to, and a Retry that is checked again right before it is
  pressed (a panel that changed in between is not pressed) are all proven by
  the counts.
- The connector flow — type the mention, find the menu, choose the app,
  see the pill — is proven against the jsdom fixtures and over a fake page.
  The live page is not: the menu's and the pill's markup are the reference's
  probes, byte for byte, so what is proven here is that the port reads the
  menu and the pill the way the reference did.
- The oversized-prompt recovery of #33 is specified, not implemented: its
  corpus cases are owned, not decided, until the policy lands.
- The DOM harness proves the probes against the fixtures of the renderers it
  knows. A renderer that is not in the fixtures is not proven.
- The endpoint is driven through `httpx` against the ASGI application, so
  most of what a socket adds (timeouts, a client that reconnects) is not
  proven. The one exception is the disconnect: a real `uvicorn` on a real
  socket is used to prove that a client that hangs up cancels the turn and
  frees the surface for the next request — and that the request watcher is
  gone once the answer was sent, so nothing is left waiting for the next
  ASGI event. `respx` is not a dependency: there is
  no second HTTP client to disagree with `httpx`.

## Related

- [The boundary map](architecture.md) — which layer each test belongs to
- [The contract](contract/) — what the tests compare against
- [The migration plan](migration-plan.md) — the parity gates P1–P14
