# The boundary map

Where every piece of the Python implementation lives, who owns which resource,
and which import direction `import-linter` enforces.

The *decision* — the runtime, the libraries, the lock primitive, the async
model — is in [ADR 0001](adr/0001-python-migration.md). This document is the
map of the package that decision produced: it changes when the package grows,
and it is short on purpose.

The behavior of every layer is fixed by
[`contract/contract.json`](contract/contract.json). The map says where the
code lives; the contract says what it does.

## The layers

```
cli
 ├─► application ─────────────► domain
 ├─► adapters/browser ─────────► infrastructure ─► domain
 ├─► adapters/tools ───────────► domain, application.ports, adapters.git
 ├─► adapters/git ─────────────► domain, adapters/process.output (a leaf)
 ├─► adapters/process ─────────► application.ports, domain
 └─► adapters/mcp, adapters/http ► application, domain
```

An arrow points from a layer to what it may import. The composition root
(`cli`) wires the adapters; the use cases (`application`) know the domain and
nothing else.

| Layer | Holds | May import |
|---|---|---|
| `domain` | The typed errors, the request and receipt states, the protocol-neutral models, the invariants. | nothing of the project |
| `application` | The use cases: ask, run, review, work, handoff, resume, cancel — plus the ports they declare. | `domain` |
| `adapters/browser` | The `chrome-use` subprocess adapter, the DOM probes, the conversation transport, the turn state machine. | `domain`, `infrastructure` |
| `adapters/tools` | The tool catalog and schemas, the filesystem/shell/search implementations, the permission and approval policy, and the dispatcher the agent loop and the MCP server call. | `domain`, `application` (the ports it implements), `adapters/git` (the one place git runs), `adapters/process.output` (the shared bounded capture) |
| `adapters/git` | The one place `git` runs: discovery and every command through the shared bounded runner, with hooks, filter drivers and redirectors neutralised. | `domain` |
| `adapters/process` | The one bounded-capture mechanism every subprocess owner shares (`output.py`, a leaf), and the `handoff` runner over it. | `application` (the port), `domain` |
| `adapters/mcp`, `adapters/http` | The MCP servers and the Anthropic-compatible endpoint. | `application`, `domain` |
| `infrastructure` | The receipt persistence, the surface lock, the paths, the update check, the process-wide SIGTERM owner (`infrastructure/lifecycle.py`, #36). | `domain` |
| `cli` | The Typer commands and the composition root. | everything — but only to wire |

The package root (`chatgpt_use/__init__.py`) holds the version, and every
layer may read it; a module beside it is a layer of its own, and the map has
to name it before anything may depend on it.

`chatgpt_use/composition.py` is the composition root: the one module that
builds the concrete adapters and hands them to the use cases. There is no DI
container, no service locator, no event bus and no plugin framework.

The `adapters` package holds four subpackages, one per outside thing:
`adapters/browser` (the ChatGPT window), `adapters/tools` (the local
filesystem, shell and git), `adapters/mcp` and `adapters/http` (the two
servers). All four are in the tree today. What is in them differs: the tools,
the browser contents and the MCP HTTP server land with #17, #18 and #15, while
the **wire** of the two protocol adapters is already here — the MCP server on
stdio and the Anthropic-compatible endpoint, without the browser channel
behind them.

### The enforced contracts

`pyproject.toml` → `[tool.importlinter.contracts]` states the table above as
`import-linter` contracts, and `hk` runs `lint-imports` in the gate
(`mise run check`, and CI). The contracts are an allowlist: for every layer
they name everything the layer may **not** import, so a dependency the map
does not allow has to be written into `pyproject.toml` to exist at all. The
contracts are:

| Contract | Says |
|---|---|
| domain is self-contained | `domain` imports no adapter, no application layer, no CLI, no composition root, no infrastructure. |
| application depends on the domain only | `application` imports no adapter, no CLI, no composition root, no infrastructure. |
| infrastructure depends on the domain only | `infrastructure` imports no adapter, no application layer, no CLI, no composition root. |
| the browser adapter depends on the domain and the infrastructure only | The browser talks to the domain and to the durable state. It imports no other adapter — neither the tools nor the two servers — no application layer, no CLI, no composition root. |
| the tool adapter depends on the domain only | The tools talk to the domain: no browser, no servers, no application layer, no durable state, no CLI, no composition root. |
| the protocol adapters depend on the application and the domain only | The MCP and the HTTP servers serve the use cases: they may import the application and the domain, never the browser, the tools or the durable state — and never each other. The two servers are separate outside things. |

The composition root is private to the CLI: every layer above forbids it, and
the CLI is the layer that is allowed to wire everything.

The contracts are the authority: they are what `lint-imports` enforces. The
table above is their readable copy, and the two are reviewed together.

`tests/python/test_import_contracts.py` breaks each edge of the table on
purpose — in a copy of the package, never in the tree — and expects the
contract that names it to break. A boundary that nothing breaks is a boundary
that is not enforced.

`tests/python/test_layer_dependencies.py` writes the same table as an
allowlist — for every layer, the layers it may depend on — and checks it
against the import graph of the tree: a layer that depends on something the
table does not allow fails, and a new module at the root of the package is a
layer of its own until the table names it. The forbidden lists of
`pyproject.toml` are checked against the same table, so they cannot fall
behind it.

`tests/python/test_architecture.py` keeps this document and the package in
step: a layer that appears in the tree without a row here fails the suite.

### The ports

A `Protocol` appears only at a real external seam, and only once there are two
concrete uses of it:

| Seam | Port | Concrete implementation |
|---|---|---|
| The browser transport | the browser port the use cases talk to | `adapters/browser` (process, page, conversation, turn) |
| The receipt store | read and write one receipt | `infrastructure` (receipt persistence) |
| The process runner | run one subprocess with a deadline | `adapters/browser/process.py` (the browser), `adapters/process/runner.py` (`handoff`, over the shared bounded capture) |
| The clock | the wall clock and the timer | `infrastructure` |

The use cases depend on the ports, never on the adapters. The ports land with
the use cases that need them (#15, #16); until then the application layer has
nothing to inject, and an unused `Protocol` would be an abstraction without a
use.

### Two process contracts, on purpose

There is **one bounded-capture mechanism** — `adapters/process/output.py` —
and **two owners** with different lifecycles. That is the split, not an
oversight:

| Owner | What it owns | Why it is not the other one |
|---|---|---|
| `adapters/process/runner.py` | One `handoff` command: an argv, a deadline, a report. | Runs to completion and exits. Its result is text the caller reads. |
| `adapters/browser/process.py` | The `chrome-use` session: spawn, health, shutdown, restart. | A long-lived process with a lifecycle of its own: it is started before a turn, kept across turns, and deliberately NOT killed by a turn's timeout. |

Both share the capture, the cap, the process-tree kill and the wait loop. What
they must not share is a single "universal ProcessRunner" class: a session that
outlives the request and a command that answers one are different contracts,
and one class pretending to be both would make the browser's shutdown path look
like a command's exit.

## Resource ownership

Every resource has exactly one owner. The owner creates it, releases it, and
is the only layer that may kill it.

| Resource | Owner | Lifetime | Notes |
|---|---|---|---|
| The `chrome-use` process | the invocation that spawned it | one invocation | A timeout or a cancellation kills this process and nothing else — never the daemon, never Chrome, never another tab. |
| The Chrome profile and the tab | the user, not the tool | the user's session | The tool drives a tab; it never creates or destroys the profile. |
| The surface lock (`~/.chatgpt-web.lock`) | the process that holds it | the whole turn, or the server's lifetime | Held outside the state directory, because it guards the shared ChatGPT surface. Never unlinked: the OS releases it when the descriptor closes. |
| The receipts (`~/.chatgpt-use/requests/<id>.json`) | `infrastructure` | longer than the request | Written temp-file + rename, so a half-written receipt is impossible. Read by callers that may still run the Rust binary. |
| The auth store (`~/.chatgpt-use/auth.json`) | `infrastructure` | longer than the request | The MCP server's token store. |
| The update-check cache | `infrastructure` | one cache lifetime | Never on the request path. |
| The cancellation marker | the request that owns it | one request | The name carries the owner's token, so a stale marker cannot act on a later run. |
| The composition root's wiring | `cli` | the process | Plain constructor arguments; nothing else holds a reference. |

The reasoning behind the lock, the cancellation routes and the race scenarios
is in [`browser-ownership.md`](browser-ownership.md) (#6).

## The splits that are not done by line count

The two monoliths of the Rust tree are split by responsibility, not by
porting module by module:

| Rust file | Python split | Lands with |
|---|---|---|
| `src/channel.rs` | the process adapter, the page adapter (the DOM probes), the conversation adapter (pinning, identity, reconnect), the turn state machine (submit, observe, complete) | #15, #16 |
| `src/tools.rs` | the catalog and the schemas, the filesystem tools, the shell tool, the git tools, the skills tools, the permission/approval policy | #17 |

The process adapter is already there
(`adapters/browser/process.py`): one deadline, one cleanup path, one place
where a child is stopped.

## Related

- [ADR 0001 — the runtime, the libraries, the decision](adr/0001-python-migration.md)
- [The migration plan](migration-plan.md) — what is built when
- [The test suite](testing.md) — what proves each layer
- [The contract](contract/) — what the behavior is
