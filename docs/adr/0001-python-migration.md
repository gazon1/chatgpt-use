# ADR 0001 — The Python runtime, packaging and libraries

- **Status:** accepted
- **Date:** 2026-11-30
- **Issue:** #13 (contract + architecture gate), parent #21
- **Supersedes:** nothing. Adds to the target stack in #21, which was explicitly
  "subject to ADR in #13".

## Context

`chatgpt-use` is an integration and orchestration CLI, not a compute program:
it drives a browser through `chrome-use`, exposes an MCP server over HTTP and
over stdio, serves an Anthropic-compatible HTTP/SSE endpoint, executes local
tools, and keeps durable receipts. Runtime performance is not the bottleneck;
iteration speed and the amount of hand-written protocol code are.

Today all of that is Rust, but the parts that carry the risk are the parts
nobody wants to own: a hand-written JSON-RPC/MCP implementation, a hand-written
HTTP server, a hand-written CLI parser surface, a hand-written lock primitive
and a hand-written tool executor. The behavior is now frozen in
[`../contract/`](../contract/), so the port is a re-implementation against a
known target rather than a rewrite from memory.

The question this ADR answers: **what does the Python implementation look like
as a set of choices, and which choices are rejected?**

## Decision

### Runtime

**Python 3.12+, with the exact minor pinned separately** (in `mise.toml` and
in `requires-python`).

3.12 is the floor because it is the first version with the typing and
`asyncio` behaviour the port needs to rely on (`TaskGroup`, `asyncio.timeout`
as a first-class construct, `typing.override`). The exact minor is pinned in
one place, so a new patch release is a deliberate bump rather than a surprise.

**Accepted.** 3.12+ with a pinned minor.
**Rejected.** 3.11 — no `asyncio.timeout` as a context manager, weaker typing.
**Rejected.** 3.13+ as the floor — raises the barrier for users on
distribution channels without buying anything the port needs.

### Packaging and distribution

**`uv` + `pyproject.toml` + `uv.lock`.** One lockfile, one resolver, one
`uv sync`. The lock is committed; CI uses `uv sync --locked` and
`uv run --locked`.

**Distribution:** `uv tool install` / `pipx` first. The Rust build shipped
self-contained binaries through a GitHub Release; Python ships a wheel plus a
small console script, and the installer becomes "install the tool" instead of
"download a binary".

**Accepted.** `uv` for the lock and the environment, `uv tool install` /
`pipx` for the primary distribution route.
**Rejected.** `poetry` — a second resolver and a second lockfile format for no
gain. `pip-tools` — same problem, weaker tooling.
**Rejected.** PyInstaller standalone binaries as the primary route — a frozen
bundle is a second packaging story to maintain, and the binary is not the
product. **Revisit** only if a platform proves to need it (see #7).

### CLI

**Typer.** It builds on Click; the flag names, defaults, `--help` structure
and exit code 2 for a usage error all follow from the same conventions clap
uses today.

**Accepted.** Typer.
**Rejected.** `argparse` — no subcommand/flag-group ergonomics, and the help
output would be a second contract to freeze. `click` alone — Typer is
strictly a layer on top and removes the type-annotation boilerplate.

### Models

**Pydantic v2 at the external boundaries** — anything that parses untrusted
input: CLI arguments, HTTP request bodies, MCP tool arguments, OAuth
parameters, JSON Schema validation. **Plain dataclasses and enums internally** —
the domain model, the turn state machine, the receipt, the tool results.

**Accepted.** Pydantic at the edges, dataclasses/enums inside.
**Rejected.** Pydantic everywhere — dataclasses are faster to write, easier to
compare and impossible to accidentally accept a half-built object. Dataclasses
everywhere — hand-rolling validation at the boundary is where bugs live.

### Async

**asyncio**, for the browser subprocess lifecycle and the long-running request
orchestration only. Everything that is a plain function stays a plain
function.

**Accepted.** asyncio.
**Rejected.** `trio` — no ecosystem reason to prefer it here, and the MCP SDK
is asyncio-native. Threads everywhere — the subprocess and lock lifecycles are
I/O-bound and cancel cleanly; threads would make "terminate only the
invocation-owned process" much harder to prove.

### MCP

**The official MCP Python SDK for both servers** — `mcp` (HTTP + stdio
transports) for `mcp` and `agent-mcp`. The hand-written JSON-RPC framing,
method dispatch, `notifications/progress`, `notifications/cancelled` and the
error codes go away and are replaced by the SDK's implementation of the same
protocol.

**Accepted.** The official SDK.
**Rejected.** Keeping the hand-written servers — the epic forbids building a
custom MCP/JSON-RPC implementation where a maintained library covers it, and
the SDK is the maintained library. `fastmcp` — a wrapper over the same SDK
whose extra layer we would have to learn anyway.

### HTTP

**Litestar** for the Anthropic-compatible `/v1/messages` adapter — routing,
SSE responses, typed request/response schemas, OpenAPI generation.

**Accepted.** Litestar.
**Rejected.** `starlette` — a lower-level ASGI toolkit; Litestar gives typed
handlers and schema generation for the same work. `fastapi` — the closest
alternative; Litestar is chosen for its typed-dataclass-first design, which
matches the "Pydantic at the boundary, dataclasses inside" decision. `aiohttp`
— hand-rolled routing and SSE.

### The cross-process lock

**Raw `fcntl.flock` on POSIX and `msvcrt.locking` on Windows, through one
small internal module.** Not `filelock`, not `portalocker`.

The reason is interoperability, not preference: the lock file is
`~/.chatgpt-web.lock`, **outside** the state directory, precisely because
other tools (chatgpt-imagegen) lock the same shared ChatGPT surface. During
the transition the Rust binary and the Python binary will both be in use, and
they have to exclude *each other*. A lock is only shared if both sides use the
same primitive and the same byte range. `filelock` and `portalocker` use
platform-specific primitives that are not guaranteed to be the same as POSIX
`flock` on the same file, so the guarantee would depend on a library's
internals rather than on the OS.

**Accepted.** A ~40-line internal lock module over `fcntl.flock` /
`msvcrt.locking`, with the busy-wait, cancellation and deadline semantics
specified by #4 and proven by #5's offline OS integration tests.
**Rejected.** `filelock.AsyncFileLock` — cannot be relied on to be
byte-compatible with the Rust `flock` during the transition. `portalocker` —
same objection, plus a synchronous API that would need wrapping anyway.
**Rejected.** A named pipe / socket server — a second process to own and to
clean up, for a lock that is one file.

This decision supersedes the "filelock or portalocker, selected after OS
integration tests" line in #21: the OS integration tests are still required
(#5), but the primitive is chosen now, because interoperability with the
existing Rust binary is the deciding constraint.

### Tooling

| Purpose | Tool |
|---|---|
| Environment + task runner | `mise` |
| Git hooks / local gates | `hk` |
| Lint + format | `ruff` |
| Types | `basedpyright` |
| Tests | `pytest` + `pytest-asyncio` |
| Property tests | `hypothesis` |
| Import direction | `import-linter` |
| Mutation testing | `mutmut`, targeted at the turn state machine only |

**Accepted.** The stack above. `hk` is the single entry point: the same
commands run locally and in CI, so CI cannot drift from what a developer ran.
**Rejected.** `pre-commit` — a second configuration language next to `hk`.
`mypy` — `basedpyright` is stricter and faster on this codebase's shape.

## Module boundaries and dependency direction

The package is layered, and the layers may only import downwards:

```
cli  ─────────────► application ─────────► domain
                       │                     ▲
                       ▼                     │
                adapters/browser   adapters/tools   adapters/mcp   adapters/http
                       │                     ▲
                       ▼                     │
                 infrastructure ─────────────┘
```

| Layer | Holds | May import |
|---|---|---|
| `domain` | Typed errors, request/receipt states, the turn state machine's states, protocol-neutral models, invariants. | nothing from the project |
| `application` | The use cases: ask, run, review, work, handoff, resume, cancel. | `domain`, and the `Protocol` ports it declares |
| `adapters/browser` | The `chrome-use` subprocess adapter, the DOM probes, the conversation transport, the process lifecycle. | `domain`, `infrastructure` |
| `adapters/tools` | The tool catalog and schemas, the filesystem/shell/git implementations, the permission and approval policy. | `domain` |
| `adapters/mcp`, `adapters/http` | The MCP servers and the Anthropic-compatible endpoint. | `application`, `domain` |
| `infrastructure` | Receipt persistence, the lock, paths, the update check, the clock. | `domain` |
| `cli` | The Typer commands and the composition root. | everything, but only to wire |

`Protocol` interfaces appear only at real external seams: the browser
transport, the receipt store, the process runner and the clock. There is no DI
container, no service locator, no event bus and no plugin framework.

`import-linter` enforces the table above once the package exists (#11, #14).

**Browser transport is split by responsibility**, not by porting `channel.rs`
line by line: a process adapter (spawn, deadline, kill only our own process),
a page adapter (the DOM probes and scripts), a conversation adapter (pinning,
identity, reconnect) and a turn state machine (submit, observe, complete).

**Tools are split by family and policy**: the catalog and the schemas, the
filesystem tools, the shell tool, the git tools, the skills tools, and the
permission/approval policy — separately testable.

## What stays custom

| Thing | Why it cannot be a library |
|---|---|
| The DOM probes and the chrome-use command vocabulary | They are the product: the selectors, the submit-evidence rule and the completion evidence are the behavior being frozen. |
| The turn state machine | The transitions (submit → evidence → observe → complete, and the ambiguous-submit deadlock-avoidance) are the contract. |
| The permission policy for `bash` | The destructive/network/substitution rules and the secret-env filtering are policy, not plumbing. |
| The delegation packet format | It is the wire format between modes and the handoff to Codex/Claude Code; it is frozen in the contract. |
| The receipt file format | Durable, on-disk, and read by callers who may be on the old implementation. |
| The lock | ~40 lines, and the semantics (busy, cancelled, deadline) are ours. |

## Consequences

**Good.** The protocol servers, the HTTP layer and the CLI surface stop being
ours to maintain. The port has a frozen target to be tested against, and the
tests are offline.

**Bad.** The Rust and Python implementations must stay behavior-compatible
during the transition, which means the contract files are the arbiter and
every change to either side has to regenerate them. The lock decision in
particular means the Python lock module must be tested against the *Rust*
binary's lock, not only against itself.

**Neutral.** The help text will not be identical (clap vs Typer). The contract
says so: flags, defaults and exit codes are normative; prose is not.

## Links

- Contract: [`../contract/`](../contract/)
- Migration plan: [`../migration-plan.md`](../migration-plan.md)
- Parent epic: #21
- Module boundaries and import direction: #11
- Tooling and gates: #8, #9, #10
- Lock and process behavior: #2, #3, #4, #5, #6
