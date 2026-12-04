# The test suite

What the Python tree proves, how to run it, and what it does not prove yet.

The rules are not negotiable: **no test reaches chatgpt.com, a real Chrome,
the user's profile or a live chrome-use session.** A full page load is about
45 backend requests against the user's own account, and the account throttles
by request count. Everything below is offline, deterministic and checked in.

## Running it

```bash
mise run setup     # mise install + uv sync --locked
mise run check     # the whole gate: ruff, basedpyright, pytest, import-linter, typos, …
mise run test      # pytest only
mise run test-os   # the OS-level process and lock tests only
mise run mutation  # the mutation tests (opt-in, slow)
mise run test-dom  # the page probes against the DOM fixtures (node + npm)
```

`mise run check` is what CI runs, so a green local run is a green CI run.
CI runs the suite on Linux with the minimum supported Python (3.12): the
suite itself is platform-aware, and a matrix of every OS and every Python
version cost more time than it found.

## The layers

| Layer | What it proves | Where |
|---|---|---|
| Golden contract | The CLI tree, the flags, the defaults, the accepted values, the exit codes, the envelope shape, the receipt on disk. | `tests/python/test_cli_contract.py`, `test_cli_requests.py`, `test_contract_envelopes.py` |
| Unit | The parsers, the schema validation, the request defaults, the error taxonomy, the path rules, the receipt lifecycle rules. | `test_domain.py`, `test_request_defaults.py`, `test_paths.py` |
| Property | The invariants that must hold for every value: a request id is a file name, a kind is a status and an exit code, a receipt keeps its own fields, a protocol payload survives the JSON round trip and a malformed one is refused, and no submitted request is ever sent again. | `test_property_domain.py` |
| Adapter | The `chrome-use` subprocess against a fake executable, the temporary profiles and receipt directories. | `test_process_lifecycle.py`, `test_dom_probes.py` |
| DOM fixtures | The page probes really run against the DOM fixtures of each known renderer (78 assertions, node + jsdom, in CI as its own job). | `scripts/check-dom.sh` (`mise run test-dom`) |
| Process integration | Real child processes, a real cross-process lock, the timeout, the cancellation and the reaping. | `test_process_lifecycle.py`, `test_surface_lock.py` |
| Protocol | The wire itself: the MCP server is driven by the official SDK client over stdio, the Anthropic-compatible endpoint by a real HTTP client. The shapes, the codes, the tool results, the message and the SSE event order are the contract's. | `test_mcp_protocol.py`, `test_http_protocol.py`, `test_protocol_contract.py`, `test_protocol_gate.py` |
| Failure corpus | Every case of the corpus says who decides it, and the name is real. | `test_failure_corpus.py` |
| Architecture | The layer map and the import direction. | `test_architecture.py`, `lint-imports` |
| Contract coverage | Every part of `docs/contract/contract.json` is either decided by a test or owned by an issue. | `test_contract_coverage.py` |

The property tests use [Hypothesis](https://hypothesis.readthedocs.io): they
generate the inputs and shrink the counterexample, so a rule is checked for
every value rather than for the three a test author thought of.

The async tests do not need a plugin: they call `asyncio.run` themselves, so
the suite stays backend-agnostic.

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
