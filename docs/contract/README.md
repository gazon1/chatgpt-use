# The frozen contract

What `chatgpt-use` promises its callers, frozen before the Python port starts.
Anything a machine caller can observe is in here, in a form the Python
implementation can be tested against.

| File | What it is |
|---|---|
| [`contract.json`](contract.json) | The whole public surface as one machine-readable document: the CLI tree, the envelopes, the statuses, the exit codes, the receipt lifecycle, the delegation packet, the tool schemas, both MCP servers, the Anthropic-compatible endpoint, the OAuth flow, the paths and the environment. |
| [`CLI.md`](CLI.md) | The same facts in prose: every command, flag, default, what goes to stdout and what to stderr, the exit codes, the state paths, the environment variables, install and release. |
| [`help.txt`](help.txt) | A snapshot of `--version` and every `--help`, as rendered today. Informative, not normative. |
| [`failure-corpus.json`](failure-corpus.json) | The failure-semantics corpus as data: every case with its required and forbidden outcome, and whether a test decides it. Maintained by hand beside [`../failure-semantics-corpus.md`](../failure-semantics-corpus.md), and the test suite holds the two to the same cases. |
| [`BASELINE.md`](BASELINE.md) | Which commit this contract describes, how it was generated, and the disposition of every behavior that is not simply `preserve`. Start here. |
| [`FIXTURES.md`](FIXTURES.md) | Which fields are normalized, which must match exactly, and how a fixture update is reviewed. |

`contract.json` and `failure-corpus.json` are **maintained by hand**. The
generators that used to write them went with the Rust tree (#20), and there
is no second copy of the surface to derive them from. What keeps them honest
is the test suite: a change to the public surface has to be a deliberate
change to the contract, and the suite is what says so.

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

Each arg in `contract.json` carries two defaults: `default` (what the CLI
framework declares — clap in the reference, Typer in this tree) and
`effective_default` (`{value, meaning}` — the value that applies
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

`failure-corpus.json` is maintained the same way, beside the markdown it
mirrors: `test_failure_corpus.py` fails if the two stop saying the same
cases, and `test_corpus_coverage.py` fails if a case claims a test that does
not exist.

The tests:

| Test | What it fails on |
|---|---|
| `tests/python/test_contract_coverage.py::test_every_part_of_the_contract_is_decided_or_owned` | A part of the contract that no test decides and no issue owns. The map in that file is the whole inventory: the CLI, the envelopes, the statuses, the exit codes, the receipts, the delegation packet, the tools, both MCP servers, the Anthropic-compatible endpoint, the OAuth flow, the paths and the environment. |
| `tests/python/test_cli_contract.py` | A command, a flag, a default or a usage error that the contract does not have — or one it has and the CLI does not. |
| `tests/python/test_contract_envelopes.py` | An envelope whose shape, status or error kind is not the contract's. |
| `tests/python/test_failure_corpus.py::test_the_markdown_and_the_json_are_the_same_corpus` | A corpus case added, changed or removed. |
| `tests/python/test_corpus_coverage.py::test_every_case_that_is_decided_offline_names_a_test_that_exists` | A corpus case claiming a test that is not a real, non-ignored test at the node path it names — a name that merely appears elsewhere does not count. |
| `tests/python/test_corpus_coverage.py::test_a_case_that_nobody_decides_says_why` | A case nobody checks, without a reason. |

Two guards the crate used to carry have no Python counterpart yet, and the
map says so instead of pretending: the `environment` section is owned by
issue #15, and `help.txt` is informative — it is a snapshot of the CLI's own
`--help` rendering, not a normative file.

The corpus parser also fails loudly on a table row whose cell count does not
match the header, rather than dropping it: a literal pipe in a case would
otherwise silently remove a case from the corpus.

### Changing the contract files

There is no generator to run: the crate that produced these files is gone, and
the files are maintained here. A deliberate change to the public surface is
an edit of `contract.json` and of the prose that describes it, and the test
suite is what says whether the change is complete — `mise run check` fails on
the part of the surface nobody updated. Read the diff: the diff is the review
of the change.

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
  prose corpus the machine-readable one is kept in step with.
- [`../adr/0001-python-migration.md`](../adr/0001-python-migration.md) — why
  the port is Python, and with what.
- [`../migration-plan.md`](../migration-plan.md) — the phases, the
  dependencies between them and the parity gate each phase has to pass.
