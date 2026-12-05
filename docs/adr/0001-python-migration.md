# ADR 0001 — The Python runtime, packaging and libraries

- **Status:** accepted
- **Date:** 2026-11-30
- **Issue:** #13 (contract + architecture gate), parent #21
- **Supersedes:** nothing. Adds to the target stack in #21, which was explicitly
  "subject to ADR in #13".
- **Superseded in part by:** ADR 0003 — the type checker is `ty` (issue #54).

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

The stdio server already runs on the SDK (#12): what stays in the adapter is
what the contract fixes and the SDK does not have — the tool catalog, the
argument validation (Pydantic, one source for the advertised schema and for
the validation) and the stdio framing that answers a line that is not JSON
with the contract's parse error. The MCP HTTP server arrives with #18.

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
| Types | `ty` (ADR 0003) |
| Tests | `pytest` + `pytest-asyncio` |
| Property tests | `hypothesis` |
| Import direction | `import-linter` |
| Mutation testing | `mutmut`, targeted at the turn state machine only |

**Accepted.** The stack above. `hk` is the single entry point: the same
commands run locally and in CI, so CI cannot drift from what a developer ran.
**Rejected.** `pre-commit` — a second configuration language next to `hk`.
`mypy` — `ty` replaced `basedpyright` (ADR 0003) and is faster on this codebase's shape.

### Decisions at a glance

The same choices as a table, so a reviewer can check the set without reading
the prose. Versions are constraints, not pins: the exact versions live in
`uv.lock` and the toolchain pin (#8). "Custom" means the port keeps its own
code and the row says what it replaces.

| Need | Decision | Version | Rejected | Why | Custom | Owner |
|---|---|---|---|---|---|---|
| Runtime | CPython | `>=3.12,<4` (minor pinned in `mise.toml`) | 3.11 (no `asyncio.timeout`); 3.13+ as the floor | the floor buys `TaskGroup` and `asyncio.timeout` without excluding distribution channels | no | #8 |
| Packaging | `uv` + `pyproject.toml` + `uv.lock` | `uv` as pinned by #8 | `poetry`, `pip-tools` | one resolver, one lockfile, `uv sync --locked` in CI | no | #8 |
| Distribution | `uv tool install` / `pipx` | — | PyInstaller as primary | a frozen bundle is a second packaging story | no | #7 |
| CLI | Typer | `>=0.12` | `argparse`, bare `click` | flag names, `--help` shape and exit 2 follow from one convention | no | #14 |
| Models | Pydantic v2 at the boundary, dataclasses inside | `pydantic>=2.7,<3` | Pydantic everywhere; dataclasses everywhere | validation belongs where untrusted input enters | no | #14 |
| Async | `asyncio` | stdlib | `trio`, threads | the MCP SDK is asyncio-native; threads make "kill only our process" harder to prove | no | #15 |
| MCP | Official MCP Python SDK | `mcp>=2,<3` | hand-written servers, `fastmcp` | the SDK is the maintained implementation of the protocol we currently hand-roll | no | #18 |
| HTTP/SSE | Litestar | `litestar>=2` | `starlette`, `fastapi`, `aiohttp` | typed handlers and SSE for the `/v1/messages` adapter | no | #19 |
| Cross-process lock | `fcntl.flock` / `msvcrt.locking` | stdlib, ~40 lines | `filelock`, `portalocker` | byte-compatibility with the Rust `flock` during the transition | **yes** | #4 |
| JSON Schema | `jsonschema` | `>=4.22` | hand-rolled validation | it is already what `ask --output-schema` uses on the Rust side | no | #16 |
| Tests | `pytest` + `pytest-asyncio` | `pytest>=8` | `unittest` | fixtures, parametrization, asyncio mode | no | #12 |
| Property tests | `hypothesis` | `>=6.100` | hand-written generators | shrinks counterexamples for the turn state machine | no | #12 |
| Lint/format | `ruff` | pinned by #8 | `flake8`+`black`+`isort` | one tool, one config | no | #9 |
| Types | `ty` | pinned by #8 | `mypy`, `basedpyright` | one checker, faster on this shape | no | #9, #54 |
| Import direction | `import-linter` | `>=2` | review discipline alone | the ADR's layer table is enforced, not advised | no | #11 |
| Mutation | `mutmut` | pinned by #8 | — | targeted at the turn state machine only | no | #12 |
| Browser driver | `chrome-use` (external) | the user's install | — | another project's contract; the port depends on it as the Rust binary does | no | #15 |

Every "custom: yes" is explained in *What stays custom* below. A library whose
maintenance status is unknown at implementation time is a dependency decision
for the issue that adds it, recorded in the same row shape.

## Concurrency, ownership and cancellation

Global ChatGPT concurrency is exactly **1**, and the ADR has to say how the
port keeps that, because a lock that is *narrower* than the resource is the
easiest way to look correct per command and still send two turns at once.
The full investigation is #6; this section is the decision the port is built
on and the constraints it may not violate.

### The resource map

| Resource | Shared by | Owned by one invocation |
|---|---|---|
| The ChatGPT **account** — the thing that rate-limits | every process on the machine, and other tools in the family (`chatgpt-imagegen`) | nothing |
| The **surface lock** at `~/.chatgpt-web.lock` | every process that wants a ChatGPT turn | nothing |
| The Chrome **profile / daemon** | every `chrome-use` session on that profile | nothing — never killed |
| The **`chrome-use` session daemon** | every invocation that names the same `--session`, and other agents' sessions | nothing — it belongs to the *session*, not to the invocation |
| The **tab** | every invocation that names the same `--session` | nothing |
| The `chrome-use` **CLI process** | nothing | yes — the only thing a timeout may kill |
| A **receipt** at `~/.chatgpt-use/requests/<id>.json` | every process, by id | written by the owner |
| A **cancel marker** `<id>.<token>.cancel` | the owner run and whoever cancels it | the token names one run |

The daemon and the profile are two different things, and the difference decides
whether a helper process may be stopped: the daemon is per `--session` name and
outlives the invocation that started it, so it is session-owned and never
killed. [`../browser-ownership.md`](../browser-ownership.md) §1.1 carries the
ownership evidence.

The consequence: `--session` selects a **tab**, and a tab is not a mutex.
Two sessions are two tabs in one account. That is why the lock is on the
surface, not on the session.

### The lock, its hierarchy and its lifecycle

There is exactly **one** lock, and exactly **one** place that takes it:
`Channel::connect` → `SurfaceLock::acquire(busy_fail, wait_limit)`. Every
path that can touch a ChatGPT tab goes through `Channel::connect` — `resume`
included, through `Channel::attach`, which calls `connect` and then pins the
conversation. A CLI run, an HTTP request and an MCP tool call therefore contend
on the same file, which is the only way "concurrency is 1 across entry points"
can be true.

```
process starts
  └─ Channel::connect
       ├─ cooldown check            ← may refuse before any lock or browser
       ├─ SurfaceLock::acquire      ← the single serialization point
       │    ├─ try_lock             → owned, continue
       │    ├─ busy_fail            → ErrorKind::Busy, nothing opened
       │    ├─ cancelled while queued → ErrorKind::Cancelled, submitted: no
       │    └─ deadline (== --timeout) → ErrorKind::Busy, names the holder
       ├─ find chrome-use, open the tab, wait for the composer
       └─ run the turn
            └─ close() / drop   ← releases the lock
```

Rules the port must keep:

- **Acquire before the browser.** A waiter blocks *before* opening a tab. That
  is what keeps two runs from reattaching to each other's conversation.
- **Release on drop.** The lock is owned by the channel value, not by an
  explicit unlock that an early return can skip. Rust gets this from `Drop`
  and the OS; Python gets it from a context manager around the acquirer and
  the same OS-level release.
- **The deadline is the turn budget.** `lock_wait_limit` is
  `max(--timeout, 1)` seconds. A queued run does not get a second, longer wait
  than the work it is queued behind.
- **Never delete the lock file.** The OS releases the lock when the
  descriptor closes. Unlinking it would let a third process lock a *new* inode
  while the old holder still holds the old one.

### Where each entry point sits

| Entry point | Takes the surface lock | Can send a turn | Notes |
|---|---|---|---|
| `ask`, `run`, `review`, `work`, `refresh` | yes | yes | one connect, one turn, released when the channel closes |
| `serve` | **yes, once at startup — held for the server's whole lifetime** | yes | requests are then handled serially on that one channel. A running `serve` keeps other runs waiting on the surface lock, which is a real property of the tool today, not an artifact. |
| `agent-mcp` | yes, per tool call | yes | each `ask` tool call reconnects through `ask::execute`; it returns `busy` at once rather than queueing |
| `resume` | yes, through `Channel::attach` | **no** | `attach` calls `connect` and pins the conversation id; it only observes |
| `cancel` | **only when the owner is already gone** | no | Three routes, decided by the receipt. A settled request touches nothing. A live owner is signalled, or marked if it is an `agent-mcp` server — neither takes the lock, so cancellation answers while another run holds it. A **dead** owner with a recorded conversation is the one route that takes the lock: it attaches through `Channel::attach` to stop the generation server-side. |
| `status` | **no** | no | reads the receipt only |
| `handoff`, `init`, `upgrade` | no | no | touch no ChatGPT surface |

`status` deliberately never takes the lock: it must answer while another run
holds it, which is the whole point of a receipt. `cancel` takes the lock **only
on the dead-owner route**. That route is not a free read: it opens a tab and
stops a reply that is still generating, so it is a real browser operation and it
serializes like one. The other two routes — signal a live owner, mark a live
`agent-mcp` server — touch neither the browser nor the lock.

The port must keep that split. Implementing *all* of `cancel` outside the lock
would let a dead-owner cancellation drive the browser while another process is
mid-turn; implementing *none* of it inside the lock would make `cancel` block
behind an unrelated run and stop answering the moment a receipt exists.

### Cancellation ownership

- A CLI-owned request is cancelled by signalling **that process**, identified
  from its receipt. Nothing else is signalled.
- An `agent-mcp`-owned request must **not** be signalled: its `pid` is the
  whole server, and a signal would end every request it holds. It is cancelled
  through a marker file whose name carries the owner's token, so a refused
  duplicate, a stale marker and a later retry cannot act on each other.
- A **dead** owner with a recorded conversation is stopped server-side: the
  canceller attaches to that conversation and stops the generation. This is the
  one cancellation route that takes the surface lock, because it drives the
  browser.
- A request whose owner is gone and which recorded no conversation cannot be
  stopped at all; it reports `unknown` with kind `no_conversation` rather than
  guessing at a chat.
- A timeout kills the `chrome-use` process **this invocation spawned**, through
  its handle or a pidfd. Never the daemon, never Chrome, never another tab.
- A waiter cancelled while queued leaves the lock free and has sent nothing
  (`submitted: no`).

### Crash recovery and stale state

Every failure mode here is decided by the OS, not by a heuristic:

| Crash | What is left | What the next run does |
|---|---|---|
| The holder is killed | nothing — the kernel releases the lock when the descriptor closes | takes the lock normally |
| A receipt write is interrupted | the previous receipt — writes are temp-file + rename | reads the old receipt; a half-written one is not possible |
| A receipt is corrupt | an unparseable file | treats the id as **taken**, not free; never sends again |
| An owner dies mid-turn | a receipt with `submitted: yes` or `unknown` | reports `submission_unknown` / `detached`; never resends |
| A stale cancel marker survives its run | a file named with the dead run's token | the next run's token differs, so it is ignored |

There is no stale-lock heuristic because there is no lock file state to go
stale: `flock`/`LockFileEx` release on process death. That is the main reason
the ADR rejects `filelock` and `portalocker` — a wrapper that adds a pid or an
mtime check re-introduces the heuristic and can disagree with the Rust binary
about the same file.

### OS compatibility

The Rust implementation uses `std::fs::File::try_lock`, which is `flock(2)` on
POSIX and `LockFileEx` on Windows. The Python module must use the **same
primitive on the same file**, so the two implementations exclude each other
during the transition:

| OS | Primitive | What the port must do |
|---|---|---|
| Linux, macOS | `fcntl.flock(LOCK_EX \| LOCK_NB)` | `flock`, not `fcntl.lockf` (which is `POSIX` record locks and does *not* exclude a `flock`) |
| Windows | `msvcrt.locking` | matching the byte range `LockFileEx` uses; this is the case #5 has to prove first |

`fcntl.lockf` and `flock` do not exclude each other on Linux. Using the wrong
one gives a lock that looks correct in a single-implementation test and is
invisible to the Rust binary sharing the file. That distinction is the reason
for an internal ~40-line module instead of a library, and #5 owns the proof.

### The tests this decision owes

Deterministic and offline, owned by #5:

- Two independent **processes** contending for the surface lock: exactly one
  holds it, the other waits, and neither ever has two turns in flight.
- A waiter that hits its deadline returns `busy` and names the holder.
- A waiter cancelled while queued leaves the lock free.
- Killing the holder releases the lock, and nobody deleted the file to do it.
- The Python lock excludes the **Rust** binary on the same file (and vice
  versa), on every declared platform.
- `status` and `cancel` answer while the lock is held.

A guarantee without one of these is a claim, not a gate.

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

## Supported platforms and packaging constraints

The Rust release ships five targets. The port must not narrow that set without
saying so, because installation is part of the contract (P14).

| Platform | Rust target | Python requirement |
|---|---|---|
| macOS, Apple silicon | `aarch64-apple-darwin` | `>=3.12`, from `uv`/`python.org` |
| macOS, Intel | `x86_64-apple-darwin` | `>=3.12` |
| Linux, x86_64 | `x86_64-unknown-linux-gnu` (built against glibc 2.17) | `>=3.12`; **glibc 2.17 stays the floor** — see below |
| Linux, aarch64 | `aarch64-unknown-linux-gnu` (glibc 2.17) | `>=3.12` |
| Windows, x86_64 | `x86_64-pc-windows-msvc` | `>=3.12` |

**Narrowed (2026-12-04).** The Python package supports **Linux only** — the
classifiers say Linux and the README says Linux. **macOS is not supported:** the
shell tool is POSIX `sh`, and the process-group handling the tools rely on is
Linux's. The rows above are the Rust release's targets, kept for the record.

Constraints that follow from that table:

- **The glibc floor is a product constraint, not a build detail.** The Rust
  build links against glibc 2.17 through zig so the binary starts on CentOS 7,
  Ubuntu 22.04, Debian 12 and RHEL 9. A Python wheel or a `uv`-managed
  interpreter must not quietly raise that floor. #7 owns the proof.
- **Windows locks through `msvcrt.locking`, POSIX through `fcntl.flock`.** The
  two are not interchangeable, and `flock` is not `lockf`. #5 owns the
  cross-implementation proof on both.
- **No platform may require the other implementation.** During the transition
  both binaries are installed on the same machine and share
  `~/.chatgpt-web.lock`; a lock that only excludes its own implementation is a
  broken gate, not a narrow one.
- **`uv tool install` is the default route; a single-file binary is not.**
  PyInstaller is deferred (#7) and would be a second packaging story per
  platform.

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
- Baseline and dispositions: [`../contract/BASELINE.md`](../contract/BASELINE.md)
- Migration plan: [`../migration-plan.md`](../migration-plan.md)
- Feature register: [`../MIGRATION.md`](../MIGRATION.md)
- Parent epic: #21
- Module boundaries and import direction: #11
- Tooling and gates: #8, #9, #10
- Lock and process behavior: #2, #3, #4, #5, #6
- Ownership, the surface lock and cancellation: [`../browser-ownership.md`](../browser-ownership.md)
