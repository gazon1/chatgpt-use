# The frozen contract

What `chatgpt-use` promises its callers, frozen before the Python port starts.
Anything a machine caller can observe is in here, in a form the Python
implementation can be tested against.

| File | What it is |
|---|---|
| [`contract.json`](contract.json) | The whole public surface as one machine-readable document: the CLI tree, the envelopes, the statuses, the exit codes, the receipt lifecycle, the delegation packet, the tool schemas, both MCP servers, the Anthropic-compatible endpoint, the OAuth flow, the paths and the environment. |
| [`CLI.md`](CLI.md) | The same facts in prose: every command, flag, default, what goes to stdout and what to stderr, the exit codes, the state paths, the environment variables, install and release. |
| [`help.txt`](help.txt) | A snapshot of `--version` and every `--help`, as rendered today. Informative, not normative. |
| [`failure-corpus.json`](failure-corpus.json) | The failure-semantics corpus as data: every case with its required and forbidden outcome, and whether a test decides it. Generated from [`../failure-semantics-corpus.md`](../failure-semantics-corpus.md). |
| [`BASELINE.md`](BASELINE.md) | Which commit this contract describes, how it was generated, and the disposition of every behavior that is not simply `preserve`. Start here. |
| [`FIXTURES.md`](FIXTURES.md) | Which fields are normalized, which must match exactly, and how a fixture update is reviewed. |

`contract.json` and `failure-corpus.json` are **generated from the code and the
markdown**, never hand-written. That is the whole point: a change to the public
surface has to be a deliberate change to the contract, and the test suite says
so.

### One rule, three places

The same fact is written down once, and the other places point at it:

| Place | What it is |
|---|---|
| `contract.json` | **The source of truth.** The wire contract is fixed here: the routes, the request fields (and the ones that are ignored), the bodies, the events. |
| The README, the docstrings, the code comments | The **explanation**. They say why the endpoint behaves this way and where the rule lives; they do not restate the rule. |
| The tests | The **verification**. A rule the contract states is checked against the implementation — `tests/python/test_contract_coverage.py` is the map of what decides what. |

A rule that is nowhere in the contract does not exist: change the contract
first, then the code. Where the Python port differs from the Rust reference,
the difference is not a second contract — it is a row in
[`BASELINE.md`](BASELINE.md).

Each arg in `contract.json` carries two defaults: `default` (what clap
declares) and `effective_default` (`{value, meaning}` — the value that applies
when the flag is omitted, and why). They differ for `--session`, `--model`,
`--timeout`, `--cwd`, `mcp --token`, `mcp --skills-dir`, `refresh --url` and
`ask --stdin`. **Port `effective_default`**, not `default`; `CLI.md` explains
the difference.

## How it is kept honest

`contract.json` is the source of truth and is maintained here, not generated:
the Rust tree that used to produce it was removed (#20), and there is no
second copy of the surface to derive it from. What keeps it honest is the test
suite — `test_cli_contract.py` for the command surface, `test_tools.py` for the
tool catalog, `test_mcp_remote.py` for the MCP tool list, and
`test_contract_coverage.py` for the map of what decides what. The prose files
here are informative; the JSON is normative.

The tests:

| Test | What it fails on |
|---|---|
| `contract::tests::the_checked_in_contract_matches_the_code` | Any change to the CLI, envelopes, statuses, exit codes, receipts, tools, MCP, serve, OAuth, paths or environment. |
| `contract::tests::the_checked_in_help_matches_the_code` | Any change to the rendered help. |
| `contract::tests::the_contract_lists_every_environment_variable_the_code_reads` | Reading an environment variable that the contract does not list, so the port never learns to read it. It resolves literal calls and `const` arrays, and **fails closed** on any read it cannot resolve (an indirect `var(x)`, `env::vars()`), so an unresolvable read must be reviewed and allowed by name and count instead of passing silently. |
| `contract::tests::every_command_declares_where_it_writes_and_what_it_prints` | A command without an entry in the contract's `output` section, an entry naming a non-command, or `status` declaring a write. |
| `contract::tests::the_prose_documents_every_command_the_contract_names` | A command in `contract.json` that `CLI.md` never mentions. |
| `contract::tests::every_error_status_has_an_exit_code` | A new failure kind without an exit code of its own. |
| `contract::tests::the_contract_lists_every_error_kind` | A new failure kind missing from the contract. |
| `contract::corpus::tests::the_checked_in_corpus_matches_the_markdown` | A corpus case added, changed or removed. |
| `contract::corpus::tests::every_automated_case_names_a_test_that_exists` | A corpus case claiming a test that is not a real, non-ignored `#[test]` at the module path it names — a name that merely appears elsewhere does not count. |
| `contract::corpus::tests::every_unautomated_case_says_why` | A case nobody checks, without a reason. |

The corpus parser also fails loudly on a table row whose cell count does not
match the header, rather than dropping it: a literal pipe in a case would
otherwise silently remove a case from the corpus.

### Regenerating

After a deliberate change to the public surface:

```bash
cargo test contract::tests::update_the_contract_files -- --ignored
cargo test contract::corpus::tests::update_the_corpus_file -- --ignored
```

Then read the diff. The diff is the review of the change.

## Parity gates for the Python port

The port is done when, for the same inputs, the two implementations agree.
The full list of gates is P1–P14 in [`../migration-plan.md`](../migration-plan.md);
these six are the ones the contract files can decide:

1. **CLI surface.** The Python `--help` output and flag table match
   `contract.json` → `cli`: same command names, same flag names, same
   defaults, same accepted values. Help *wording* may differ.
2. **Envelopes.** For the same outcome, both print the same envelope shape
   with the same `status` values and the same `error.kind` strings.
3. **Exit codes.** Same status → same code, per `contract.json` →
   `exit_codes.by_status`. `cancel` forces 0 for `cancelled` and
   `already_finished` in both.
4. **Receipts.** The same request id produces the same receipt fields, the
   same state names, and the same "may this id be sent again" rule.
5. **Corpus.** Every case marked `automated: true` in `failure-corpus.json` is
   decided by a test in the Python tree that passes.
6. **Servers.** The MCP servers and the Anthropic endpoint answer with the
   same routes, status codes and payload shapes — including the SSE event
   order and the JSON-RPC error codes.

Gate 5 is the one that can run entirely offline. Gates 1–4 are offline too.
Gate 6 needs a live ChatGPT for the transport itself, but its *shape* can be
checked against the contract with fixtures.

## What is NOT in the contract

- The wording of help text and of error messages.
- The internal structure of the code — only its observable behavior.
- Anything about live ChatGPT behavior that has not been observed. The
  failure corpus marks those cases as not automated, with the reason.
- The `chrome-use` browser driver itself: `chatgpt-use` depends on it and
  the port will too, but its behavior is another project's contract.

## Related

- [`../failure-semantics-corpus.md`](../failure-semantics-corpus.md) — the
  prose corpus the machine-readable one is generated from.
- [`../adr/0001-python-migration.md`](../adr/0001-python-migration.md) — why
  the port is Python, and with what.
- [`../migration-plan.md`](../migration-plan.md) — the phases, the
  dependencies between them and the parity gate each phase has to pass.
