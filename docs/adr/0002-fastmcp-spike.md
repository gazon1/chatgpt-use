# ADR 0002 — FastMCP is adopted for both MCP servers

- **Status:** accepted
- **Date:** 2026-12-07
- **Issue:** #64
- **Supersedes:** the no-go in the first version of this ADR. That version
  measured FastMCP against the OLD frozen wire and called the gaps
  disqualifying. The wire was the wrong question: the product's invariants
  are the question, and they are answerable.

## Context

`chatgpt-use` serves two MCP servers:

- `agent-mcp`, on stdio, for a caller (an agent) that drives the user's
  ChatGPT subscription: `ask`, `status`, `resume`, `cancel`;
- `mcp`, on Streamable HTTP, for the local project tools, behind a tunnel.

Both are written on the official MCP Python SDK (`mcp` v2). The SDK does the
protocol, and the project's own code does everything the SDK does not: the
framing shim on stdio, the tool catalog, the argument validation, the error
format, the progress notifications, the token gate, the body limit, the call
cap and the app composition. That own code is the thing a framework could
replace.

Issue #64 asked whether PrefectHQ's `fastmcp` could replace more of that
adapter without changing the contract. This ADR is the answer, and the
evidence is in `spikes/fastmcp/`: two prototypes of both servers, measured
on the raw wire.

## What was measured

Two implementations, side by side:

- `spikes/fastmcp/prototype.py` — the first prototype: the frozen wire kept,
  FastMCP's classes wrapped around it (`ContractTool`, `ContractMiddleware`,
  `HttpStack`). It answers the old contract exactly where FastMCP allows it,
  and it needs adapters everywhere else.
- `spikes/fastmcp/native.py` — the second prototype: FastMCP's public API
  from the start. No `Tool` subclass, no `to_mcp_tool` override, no
  middleware, no own transport. The tools are functions, the arguments are
  the project's own Pydantic models, and the framework does the protocol.

31 tests: 28 pass, 3 are `xfail(strict=True)` with the reason attached (the
three places where FastMCP cannot answer the OLD wire).

### The invariants, and what each implementation does with them

| The product promises | FastMCP-native | The official SDK, today |
| --- | --- | --- |
| `agent-mcp` is exactly `ask/status/resume/cancel` | the catalog is the four tools | the same |
| the remote server publishes only its profile's tools | the catalog is the profile's | the same |
| a cancellation reaches the owner of the operation | the request's scope is cancelled, the flag is set, the runner's own subprocess dies — measured | the same, in more code |
| one ChatGPT operation at a time | not the MCP layer's job (the request layer owns it) | the same |
| an ambiguous send is never retried | FastMCP does not retry a tool call | the same |
| the HTTP body size limit | `max_request_body_size`, one line | our `BodyLimit`, 200 lines |
| the number of calls in flight | our `CapacityLimiter`, five lines | the same |
| the number of bodies in flight | ours, unless we drop it | our `BodyLimit` |
| authentication | `StaticTokenVerifier`, two lines | our `TokenGate`, 120 lines |
| no tool leaks between profiles | the catalog is the profile's | the same |
| shutdown leaves no orphan | the framework's lifespan closes the transport | ours |

### The size of the own code

Lines of code, comments and docstrings excluded (`ast`, so a docstring is
not code), and counted per definition, so a number can be attributed:

| | official SDK, today | of which the MCP glue | FastMCP-native |
| --- | --- | --- | --- |
| the caller-facing server (`adapters/mcp/server.py`) | 325 | 192 | 93 |
| the remote server (`adapters/mcp/remote.py`) | 546 | 280 | 103 |
| the first prototype, for comparison | — | — | 192 |

What the "MCP glue" column is: the framing shim, the catalog builder, the
schema normaliser, the argument-error mapping, the dispatch and its error
plumbing, the protocol-version pinning, the progress machinery, the token
gate, the path alias and the body limit — the code that exists because the
SDK does not do it for us.

What stays in the FastMCP column, and would stay in a migration: the
argument models (95 lines in `server.py`, unchanged), the tool catalog, the
executor, the read-only refusal, the active-call registry, the body
CONCURRENCY limit and the read deadline (about 60 of `BodyLimit`'s 98
lines), the `?token=` form, the uvicorn composition, the signal ownership
and the shutdown policy.

The FastMCP-native column is the spike's own files: 56 lines for the
caller-facing server, 85 for the remote server, 18 for the `?token=`
wrapper and 37 for the adapter that builds a tool's signature from a model
(counted once, in the caller-facing row, because both servers use it). The
spike does not implement the process layer, the OAuth server or the
announcement log, so those lines are not in the FastMCP column to begin
with. The honest reading: **FastMCP removes the protocol glue and leaves
the policy, the business and the process layers alone.** The adapter is the
only glue the FastMCP-native design keeps, and it exists so that the model
stays the ONE description of the arguments.

### The migration, measured (issues #91 and #92)

The migration has landed, and the numbers are the ones the tree carries now.
The same counter (`ast`, comments and docstrings excluded) on the same two
files, before and after:

| | the SDK adapter, before | the port, after | the spike's forecast |
| --- | --- | --- | --- |
| the caller-facing server, whole file (`adapters/mcp/server.py`) | 341 | 228 | — |
| ... of which the FastMCP-facing layer | 192 | 103 | 93 |
| the remote server, whole file (`adapters/mcp/remote.py`) | 736 | 729 | — |
| ... of which the FastMCP-facing layer | 280 | 220 | 103 |

The "before" column is the code this ADR measured; the "after" column is
`src/chatgpt_use/adapters/mcp/{server,remote}.py` at the migration commit,
counted the same way (the whole-file numbers were recounted for this table:
the ADR's own table said 325 and 546, with a slightly different counter).
The FastMCP-facing layer is the code that exists
because the framework does not do it for us: the tool's signature and its
schema, the tool registration, the result shape, the progress loop, the
executor call and its cancellation contract, the read-only refusal, the
`?token=` wrapper, the app composition.

**The caller-facing server is where the prediction held.** The glue went from
192 lines to 103, against the spike's 93 (98 by the counter used here). The
adapter that builds a tool's signature from a model is 39 lines in both; the
difference is the `serve_stdio` and the `main` the port has and the spike did
not. The argument models (58 lines) and the runner are the product's own and
are not in either number.

**The remote server is where the forecast did not hold**, and the reason is
the spike's own scope: `spikes/fastmcp/native.py` does not implement the
business layer at all. Its remote server has a seven-line demo executor; the
port has the real one — the executor call with the cancellation contract, the
active-call registry, the call cap and the lifecycle port (`_execute`, 54
lines), the read-only refusal (10), the result shape (6), plus the uvicorn
composition, the announcement log, the signal ownership and the shutdown
policy that the spike never had. Counted the same way, the port's
FastMCP-facing layer is 220 lines against the spike's 122 (its remote server
plus the `?token=` wrapper). Part by part: the tool-from-schema adapter is
SMALLER in the port (61 against the spike's 73), the app composition is bigger
(70 against 31, because the port composes the OAuth mode and the read-only
middleware the spike did not have), and the port adds the read-only refusal
(10) and the result shape (6) on top.

So the acceptance number in issue #91 ("the own-code LOC of the two servers
is at or below the spike's numbers") is met for the caller-facing server's
glue and NOT met for the remote server's. It cannot be met as written: the
spike's numbers are the numbers of a server that has no catalog, no executor,
no registry, no limits, no uvicorn and no shutdown policy. The number that
answers the question the ADR asked — "did the migration bring its own glue
back?" — is the FastMCP-facing layer, and it is smaller than the SDK's on
both servers.

### What of ours survives, component by component

| Ours | In the FastMCP-native design | Verdict |
| --- | --- | --- |
| `ContractTool` (the `Tool` subclass) | gone: the tools are functions | removed |
| `LocalTool` (the `Tool` subclass) | gone: the local tools are functions too | removed |
| `ContractMiddleware` (the error format) | gone: FastMCP validates and reports | removed |
| `_envelope_result` | 11 lines: the envelope as text AND as structured content | kept — it is the product's result shape |
| `_progress_token` | gone: FastMCP's `ctx.report_progress` sends only when the caller asked | removed |
| `_report_progress` | 9 lines instead of 14: the same loop, the framework's send | kept, smaller |
| the stdio framing shim | gone: FastMCP's stdio transport | removed (the `-32700` answer goes with it) |
| `HttpStack` | gone: FastMCP's app IS the app | removed |
| `PathAlias` | gone: `http_app(path="/mcp")` serves one URL | removed (the contract published two) |
| `TokenGate` + `BearerVerifier` (120 lines) | `StaticTokenVerifier`, 2 lines | replaced |
| the `?token=` form | a small wrapper around the framework's gate | kept — a connector cannot send a header |
| `BodyLimit` (98 lines) | the size is the framework's (`max_request_body_size`); the CONCURRENCY of the bodies and the read deadline stay | partly replaced |
| the call cap (`CapacityLimiter`) | the same five lines | kept — the framework has no equivalent |
| `ToolCatalog` | the same | kept — business configuration, not a framework |
| the executor, the refusal, the registry | the same | kept — the product's own rules |
| `adapters/mcp/oauth.py` (654 lines) | FastMCP has an OAuth 2.1 provider and a JWT issuer | NOT decided here — its own spike |

Two limits that look like one and are not: the number of BODIES the server
holds (memory) and the number of tool CALLS in flight (the machine's work).
The framework has no equivalent for either, so both stay ours — and they
must not be merged into one number, because they protect different
resources.

### The libraries around it

- **FastMCP** — adopted, for both servers.
- **AnyIO** — kept. The cancellation, the task groups and the capacity
  limiter are AnyIO's in both designs, and FastMCP is built on AnyIO.
- **Pydantic** — kept, and it keeps its job: one model per tool, and the
  model validates what the runner receives. FastMCP's schema is generated
  from that model, so there is no second description of the arguments.
- **Starlette** — kept, where it is needed. FastMCP's HTTP app IS a
  Starlette app, so our own middleware (the `?token=` wrapper, the body
  concurrency limit) is Starlette middleware, and the app mounts into
  another ASGI app with its lifespan. Litestar is NOT added: the product's
  server is already Starlette-based, and a second framework would be a
  rewrite for its own sake.

### The dependency delta

`fastmcp==4.2.7` on top of the product's locked graph: **25 packages, about
17 MB** (`beartype`, `fastmcp-slim`, `cyclopts`, `rich-rst`, `watchfiles`,
`websockets`, `dnspython`, `pydantic-settings`, `py-key-value-aio`, …).
The SDK itself stays: FastMCP is a layer on top of `mcp`, so `mcp` is not
removed from the graph — it is moved under the framework.

The migration puts those 25 packages in the PRODUCT's graph, and the delta is
what was measured: `fastmcp`, `fastmcp-slim`, `aiofile`, `beartype`,
`cachetools`, `caio`, `cyclopts`, `dnspython`, `docstring-parser`,
`email-validator`, `exceptiongroup`, `griffelib`, `joserfc`, `jsonref`,
`jsonschema-path`, `openapi-pydantic`, `pathable`, `py-key-value-aio`,
`pydantic-settings`, `pyperclip`, `python-dotenv`, `rich-rst`, `uncalled-for`,
`watchfiles`, `websockets` — about 23 MB installed in the product's
environment (the spike's own venv measured 17 MB), and nothing removed. No
package is dropped from the graph: `mcp` is still there, under the framework.

### The cancellation, in detail

This is the part a thread cannot do for us, so it is measured rather than
assumed.

The runner is the browser channel: it blocks, and it polls a flag to stop
the operation it OWNS — the subprocess it started. The MCP layer's job is
to set that flag when the client cancels, and to answer nothing.

The flag is set in the `finally` of the call, not by the abandoned thread:
the request's scope is cancelled, the `finally` runs, the flag is set, and
the runner's own subprocess dies with it. `abandon_on_cancel` alone is NOT
enough — it abandons the thread and says nothing to the work the thread is
doing.

The measurement (`test_a_cancellation_reaches_the_owner_of_the_operation`):
the client cancels a call that is blocked in the runner; the server answers
nothing (the MCP rule for a cancelled request), and the process ends
promptly — which it could not do if the flag had never arrived, because the
runner would still be waiting.

Four things are checked around it, and they are the product's promises:
the cancellation reaches the runner; the runner's own subprocess ends; the
call is never re-sent (a cancelled call is not retried by anything — the
runner's contract is one send, and the request layer owns the receipt); and
the shutdown leaves no worker behind.

### The HTTP composition

The remote server is composed as: FastMCP's app (the transport and the
session manager), our middleware (the `?token=` wrapper, the body
concurrency limit and the read deadline), our tool catalog and executor,
and uvicorn underneath.

One gotcha, measured: **FastMCP's app needs its lifespan run.** Served
directly by uvicorn, the lifespan runs by itself; mounted into another ASGI
app, the parent has to carry `mcp_app.lifespan` — the framework says so
itself when the session manager's task group was never started. Our own
middleware does not forward the lifespan scope, so a composition that wraps
FastMCP's app has to run the lifespan explicitly. That is one line and one
rule, and the spike's test mounts the app into a Starlette app to keep it
honest.

## Decision

**FastMCP 4 is adopted for both MCP servers.** The official SDK stays as the
protocol implementation UNDER FastMCP; the project's own adapter code for the
protocol goes away.

**Adopted.** FastMCP's registration, validation, progress, cancellation and
transport — the parts that are the framework's job and that cost us the most
lines.

**Adopted.** FastMCP's static bearer authentication for the token mode: the
framework's 401 is better than ours, and the `?token=` form (a connector
that cannot send a header) stays as a small ASGI wrapper around it.

**Kept.** The policy layer: the body-concurrency limit and the read deadline
(the framework has no equivalent, and they bound memory, not protocol), the
call cap (an `anyio` limiter either way), the tool catalog and the
executor (business configuration, not a framework), the read-only refusal,
the active-call registry, the uvicorn composition, the signal ownership and
the shutdown policy.

**Kept, and re-measured later.** The OAuth server (`adapters/mcp/oauth.py`,
654 lines): FastMCP ships an OAuth 2.1 provider and a JWT issuer, so this
file is the biggest remaining candidate for deletion. It is NOT part of this
decision: replacing an authorization server is a security change, and it
gets its own spike (see "What would change this decision").

**Rejected.** Keeping both server frameworks. The SDK's low-level server is
what FastMCP wraps; our own use of it disappears.

## What the migration changed

The migration landed with issues #91 and #92, as its own change. It touched:

1. `adapters/mcp/server.py` — the framing shim, the catalog builder, the
   error plumbing and the progress machinery go; the four tools become
   functions over the same Pydantic models, and the runner contract is
   unchanged.
2. `adapters/mcp/remote.py` — the SDK server and the token gate go; the
   catalog, the executor, the refusal, the registry, the cap, the body
   CONCURRENCY limit and the composition stay. The SIZE part of the body
   limit stays too — see the deviation below.
3. `docs/contract/contract.json` — the wire changes where the old contract
   froze behaviour that is no longer ours to freeze:

   | the contract says | becomes | why |
   | --- | --- | --- |
   | `-32602` for a wrong argument | a tool-level error (`isError`) | FastMCP validates the arguments and reports them as a tool error; the format was a decision, not a promise to a consumer |
   | `-32700` for a line that is not JSON | nothing (the line is dropped) | the transport is the framework's; a client that sends garbage is not a consumer we serve |
   | the initialize capabilities | the framework's (`logging`, `prompts`, `resources`, `tools.listChanged`) | a client must tolerate a server that offers more |
   | the three protocol versions and the fallback | the framework's negotiation (`2024-11-05`, `2025-03-26`, `2025-06-18`, `2025-11-25`) | the client's own negotiation is what matters |
   | the exact schema spelling | the model's schema, generated by the framework | the fields and the constraints are the same; the spelling (`anyOf: [X, null]`) is not |
   | the `401` body | the framework's, in token mode | our body was a JSON-RPC envelope in an HTTP answer. In OAuth mode the gate is ours, so the body stays ours too |
   | the body-too-large `400` | **unchanged** — our `BodyLimit` still answers `400` with `-32600` | see the deviation below |
   | `POST /` and `POST /mcp` | one URL | the alias existed to serve the second URL; a client is told one |
   | `?token=` | kept, as a wrapper | a connector cannot send a header |

4. The tests — the protocol-level tests decide the contract from outside the
   process: the raw wire for stdio, a real socket for HTTP, the official SDK
   client for the catalog and the result shape. The security and the
   cancellation tests stay.

### The three deviations from this plan

**The size check stayed ours.** The framework's `max_request_body_size`
carries the same number, but it can only see a body that was already read:
`BodyLimit` is the layer that reads the body, so the check that bounds the
memory has to be there. Our answer stays `400` with a JSON-RPC `-32600` body,
and the framework's `413` is the backstop for a body that reaches it another
way.

**The OAuth mode keeps our gate.** FastMCP's `StaticTokenVerifier` checks a
static token; the OAuth mode's bearer is an access token this server issued,
bound to a resource (RFC 8707). The gate for that mode is ours, and so is its
`-32000` body.

**The framework fills the defaults.** The runner receives EVERY argument of
the tool, and an argument the caller left out arrives as `null` — the old
adapter passed only what the caller had sent. The contract says so now.

## What would change this decision

- FastMCP's OAuth provider failing to carry our security invariants (the
  client registry, the refresh rotation, the trusted-proxy rules, the issuer
  derivation). That is the one open question, and it is why
  `adapters/mcp/oauth.py` stays for now.
- The body-concurrency limit and the read deadline: if the framework grows
  equivalents, `BodyLimit` goes too.
- FastMCP's release cadence: a framework is a dependency with its own
  breaking changes, and `fastmcp` moved `_mcp_server` and the transport
  entry points between 2.x and 4.x. The spike pins 4.2.7 exactly, and the
  migration pins it exactly too.

## The evidence

- `spikes/fastmcp/native.py` — the FastMCP-native implementation of both
  servers.
- `spikes/fastmcp/prototype.py` — the first prototype, for comparison.
- `spikes/fastmcp/test_native.py` — the invariants, measured on the raw
  wire: a real subprocess on stdio, an ASGI client on HTTP.
- `spikes/fastmcp/test_spike.py` — the old contract, measured: three
  `xfail(strict=True)` cases are the three places where FastMCP cannot
  answer it.
- `spikes/fastmcp/uv.lock` — the spike's own lock file: the measurement is
  reproducible, and the product's graph does not carry the framework.
