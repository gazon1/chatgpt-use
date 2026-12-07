# ADR 0002 — PrefectHQ FastMCP is measured, and not adopted

- **Status:** accepted (no-go)
- **Date:** 2026-12-07
- **Issue:** #64
- **Supersedes in part:** ADR 0001's rejection of `fastmcp` — that reason was
  "a wrapper over the same SDK whose extra layer we would have to learn
  anyway". This ADR measures the wrapper that now exists (FastMCP 4) and
  replaces that reason with measurements.

## Context

`chatgpt-use` serves two MCP servers against a frozen behavior contract
(`docs/contract/contract.json`): a stdio server (`agent-mcp`: `ask`,
`status`, `resume`, `cancel`) and a remote server over Streamable HTTP
(`mcp`: the local project tools). Both run on the official MCP Python SDK
(`mcp` v2): the SDK does the protocol, and the contract's catalog, argument
validation, result shape, token gate, body limit and call cap are the
project's own code on top of it.

Issue #64 asked whether PrefectHQ's separate `fastmcp` package could replace
more of that low-level adapter without changing the frozen contract — and
explicitly warned that the earlier experiment, which tested the SDK's own
`MCPServer`, says nothing about FastMCP.

The spike therefore built both entry points on FastMCP 4.2.7 and measured the
raw wire against the contract:

- `spikes/fastmcp/prototype.py` — the stdio server and the remote HTTP server,
  rebuilt on FastMCP, with the project's Pydantic argument models, the
  argument reasons, the token gate, the body limit, the path alias and the
  call cap kept around it;
- `spikes/fastmcp/test_spike.py` — the measurements: raw JSON-RPC lines to a
  real subprocess on stdio, and an ASGI client on HTTP.

The spike runs in its own venv (`mise run spike-fastmcp`; its pins live in
that task, not in a requirements file). Nothing was added to
`pyproject.toml`, `uv.lock` or the published wheel.

## What was measured

| The contract fixes | FastMCP 4.2.7 | How |
| --- | --- | --- |
| `-32602` with the contract's exact message | **yes**, but only from a middleware | an exception raised inside a tool is masked into a tool-level `isError` result ("Error calling tool 'ask': …"); a middleware that raises the SDK's `MCPError` reaches the wire as a JSON-RPC error |
| the exact tool schemas, byte for byte | **yes** | a `Tool` subclass that advertises the contract's schema and overrides `to_mcp_tool` — FastMCP's own entry adds a `title`, an `outputSchema` and a `_meta` block |
| the envelope as text and as `structuredContent` | **yes** | the tool returns the `ToolResult` itself |
| `-32700` for a line that is not JSON | **no** | FastMCP's only public stdio entry point is `run_stdio_async`, which uses the SDK's `stdio_server`; the SDK drops such a line |
| the handshake the contract freezes | **no** | FastMCP always registers its prompt, resource and logging handlers, so the SDK advertises more capabilities than `{"tools": {"listChanged": false}}`; and a version the contract does not know is answered with the SDK's newest (`2025-11-25`), not the contract's `2025-06-18` |
| protocol-version negotiation for the contract's three versions | **yes** | the SDK echoes the version the client asked for |
| cancellation: a cancelled call gets no response | **yes** | the tool runs in a thread and is abandoned on cancel, as in the SDK-based server |
| progress notifications | **yes** | `ctx.report_progress`, with the token lifted from `params._meta.progressToken` |
| the remote server: the local catalog, the token gate, `?token=`, the body limit, the call cap | **yes** | but every one of them stays the project's own middleware; FastMCP adds the app, not the policy |
| the remote app in the server composition | **with a cost** | FastMCP's HTTP app needs its lifespan run (its session manager's task group), and the project's plain-ASGI middleware does not forward the lifespan scope: an adoption needs a wrapper that carries it |
| distinct catalogs for the two servers | **yes** | the stdio server has the four caller tools, the remote one the local tools |

The dependency delta is the rest of the story: FastMCP 4.2.7 installs 22
packages the project does not have (`fastmcp`, `fastmcp-slim`, `cyclopts`,
`pydantic-settings`, `rich`, `websockets`, `watchfiles`, …) and about 5.6 MB
of code, on top of the SDK it wraps. Its extras also break the project's own
tooling: `osv-scanner` resolves a requirements file by expanding the extras,
and on FastMCP's graph that resolver loops until it gives up — so the spike's
pins live in the `mise.toml` task, and an adoption would have to pin that
graph by hand.

## Decision

**The official MCP Python SDK stays. `fastmcp` is not adopted, and no runtime
dependency is added.**

**Accepted.** the SDK's low-level API, as it is today.
**Rejected.** `fastmcp` as the server framework — the parts of the contract
that FastMCP cannot serve are the parts the contract freezes hardest (the
`-32700` framing, the handshake), and reaching the low-level server FastMCP
wraps is private API, which the spike's own acceptance criteria forbid.
**Rejected.** `fastmcp` for the HTTP transport only — its app is the SDK's
transport plus a session manager that has to have its lifespan run, and the
policy the contract cares about (the token, the body limit, the call cap) is
ours either way: that is more code, not less.
**Rejected.** `fastmcp` for the tool registration only — the registration
layer is the part the contract is most specific about, and matching it needs
a `Tool` subclass, a `to_mcp_tool` override and a middleware: again more code
than the SDK's own request handlers.

## The migration delta

Nothing. No production file changes, no dependency, no contract change. The
spike stays in the tree as the evidence, and ADR 0001's `fastmcp` rejection
now has a measurement behind it.

## What would change this decision

- FastMCP serving the contract's `-32700` framing and a handshake it can pin
  to the contract's versions, over a public API that also lets the framing
  shim stay — that is, a FastMCP that owns the stdio transport rather than
  delegating it to the SDK's;
- or the contract being reopened (#13 is frozen) so that the extra
  capabilities and the SDK's version fallback become documented divergences,
  the way the remote server already documents its two.

Until then, `fastmcp` is a good framework for a project that wants auth
providers, a client SDK and tools from an OpenAPI document — and the wrong
one for a project whose wire is frozen and whose policy layer is already
written.
