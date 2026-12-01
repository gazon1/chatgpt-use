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
The suite runs on every declared platform: Linux, macOS (both architectures)
and Windows.

## The layers

| Layer | What it proves | Where |
|---|---|---|
| Golden contract | The CLI tree, the flags, the defaults, the accepted values, the exit codes, the envelope shape, the receipt on disk. | `tests/python/test_cli_contract.py`, `test_cli_requests.py`, `test_contract_envelopes.py` |
| Unit | The parsers, the schema validation, the request defaults, the error taxonomy, the path rules. | `test_domain.py`, `test_request_defaults.py`, `test_paths.py` |
| Property | The invariants that must hold for every value: a request id is a file name, a kind is a status and an exit code, a receipt keeps its own fields, a protocol payload survives the JSON round trip and a malformed one is refused. | `test_property_domain.py` |
| Adapter | The `chrome-use` subprocess against a fake executable, the temporary profiles and receipt directories, the page probes against DOM fixtures. | `test_process_lifecycle.py`, `test_dom_probes.py` |
| Process integration | Real child processes, a real cross-process lock, the timeout, the cancellation and the reaping. | `test_process_lifecycle.py`, `test_surface_lock.py` |
| Protocol | The MCP servers and the Anthropic-compatible endpoint, in-memory. | *arrives with #18 and #19* |
| Architecture | The layer map and the import direction. | `test_architecture.py`, `lint-imports` |
| Contract coverage | Every part of `docs/contract/contract.json` is either decided by a test or owned by an issue. | `test_contract_coverage.py` |

The property tests use [Hypothesis](https://hypothesis.readthedocs.io): they
generate the inputs and shrink the counterexample, so a rule is checked for
every value rather than for the three a test author thought of.

The async tests do not need a plugin: they call `asyncio.run` themselves, so
the suite stays backend-agnostic. `pytest-asyncio` arrives with the code that
is genuinely async — the browser channel (#15).

## The failure corpus

`docs/contract/failure-corpus.json` lists the cases the behavior is decided
by, and marks the ones that are automated. Six of the twenty are decided by a
passing test today; the rest need the ported commands (#15, #16) and are
listed there. A corpus case is not "covered" until a test in the Python tree
decides it.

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

## The DOM harness

The page probes are checked in (`scripts/probe-js`), so the harness runs on
node alone:

```bash
mise run test-dom
```

`scripts/update-probes.sh` refreshes the checked-in copies from the Rust
source of truth; it is the only step that needs cargo. When the probes move
into the Python browser adapter (#15), that script goes away with the Rust
tree.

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
taxonomy, the exit codes, the receipt's own fields — and it runs the domain,
property and contract tests against the mutants. It moves to the turn state
machine when that state machine exists (#15).

The current campaign kills every mutant but one, and that one changes the
accepted request-id alphabet to a set that accepts exactly the same ids — an
equivalent mutant, not a hole in the tests.

## What the suite does not prove yet

- The MCP servers and the HTTP/SSE endpoint have no Python implementation, so
  they have no protocol tests (#18, #19).
- The browser-facing behavior is proven against fixtures and the pure
  decision functions only. If something can only be confirmed live, it stays
  marked unverified — nobody runs it against the user's account.
- `respx` is not a dependency: no HTTPX client exists yet. It arrives with
  the HTTP adapter.

## Related

- [The boundary map](architecture.md) — which layer each test belongs to
- [The contract](contract/) — what the tests compare against
- [The migration plan](migration-plan.md) — the parity gates P1–P14
