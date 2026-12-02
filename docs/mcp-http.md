# The MCP servers: transport, auth, and the divergences

Two servers, deliberately different:

| Entry point | Called by | Transport | Tools |
|---|---|---|---|
| `agent-mcp` | an agent (Codex, Claude Code, …) | stdio, newline-delimited JSON-RPC | `ask`, `status`, `resume`, `cancel` only |
| `mcp` | ChatGPT, through a tunnel | HTTP, SDK Streamable HTTP | the configured local project tools |

`agent-mcp` never gains a local shell or filesystem tool. That is the boundary
issue #18 names, and `tests/python/test_init.py` and
`tests/python/test_mcp_remote.py` both assert it.

## `mcp`: the SDK's Streamable HTTP transport

The remote server is built with `mcp` v2's `Server.streamable_http_app`
(`stateless_http=True`, `json_response=True`). The handshake, capability
negotiation, session management and JSON-RPC framing are the SDK's; nothing in
this repository hand-writes them.

### Documented divergences from the frozen wire

`docs/contract/contract.json` → `mcp.http_server` was transcribed from the Rust
reference, which speaks a plain one-request-per-POST JSON-RPC 2.0 wire. The
SDK's Streamable HTTP transport does not reproduce every line of it. The
divergences are transport behaviour, not tool behaviour, and a compliant MCP
client tolerates both:

| Wire detail | Rust reference | SDK Streamable HTTP | Why it is acceptable |
|---|---|---|---|
| A notification (no `id`) | `204`, no body | `202`, no body | Both are "accepted, no response". 202 is the more literal reading of HTTP. |
| A body that is not JSON | `200` with a JSON-RPC `-32700` body | `400` | The SDK's request-body validation answers a malformed *HTTP request* as a bad request. A client that cares about JSON-RPC error codes still gets one for a well-formed body with an unknown method. |
| `initialize` protocol version | always `2024-11-05` | negotiated from the SDK's set | The SDK owns negotiation; the client and server agree on a version both speak. |
| Endpoint path | `POST /` and `POST /mcp` | `POST /` (configured) | `streamable_http_path="/"`. |

Token mode keeps the contract's gate exactly: a small ASGI `TokenGate` wraps
the SDK app, accepts `Authorization: Bearer <token>` and `?token=<token>`, and
otherwise answers `401` with the contract's `-32000` body. The SDK's own bearer
middleware is the OAuth path and does not know the query form, so it is not the
token gate.

The **tool surface** is the contract's and is fixture-tested:
`tests/python/test_mcp_remote.py` drives the server with the official SDK
client over the real transport and compares the catalog, the descriptions, the
input schemas, the result shape (`tools.mcp_result`: one text block plus
`isError`) and the read-only refusal sentence against `contract.json`.

This decision was taken deliberately (2026-12-02): the issue asks for the
official SDK transport, and the contract's tool surface is what a ChatGPT
connector actually depends on. Recorded here rather than silently diverging.

## `agent-mcp`: the stdio framing shim

`adapters/mcp/server.py` keeps a small custom framing layer around the SDK's
`Server`, in `serve_stdio` / `_handle_line`. The SDK's own stdio transport does
not reproduce the contract's behaviour for:

- **A line that is not JSON.** The contract answers `-32700 parse error` and
  keeps reading; the SDK transport closes the stream.
- **A message that is not a valid JSON-RPC message.** The contract answers
  `-32600 invalid request`; the SDK rejects it at parse time.
- **The protocol version the server answers with.** The contract fixes three
  versions and a fallback; the SDK negotiates its own set.

So the shim stays. It is bounded: it parses one line, pins the handshake
version, and writes the two protocol errors. Everything else — dispatch,
cancellation, progress, the tool handlers — is the SDK's. That is why it is a
framing shim and not a second MCP implementation.

If a future SDK release exposes the three behaviours above, the shim can go:
the tests that decide it are in `tests/python/test_mcp_protocol.py`.

## Authentication

- **Token mode (default).** `--token`, else the token `chatgpt-use init` wrote
  to `~/.chatgpt-use/auth.json`. Compared in constant time
  (`hmac.compare_digest`): a tunnel puts this on the open internet, and a
  byte-by-byte early return is a timing oracle. No token configured means the
  server accepts every request, which is the contract's
  `auth.no_token_configured` case.
- **OAuth mode.** Not ported. The contract's `oauth` section and the Rust
  `src/oauth.rs` describe an authorization-code + PKCE provider whose state is
  process-local. Mapping it onto the SDK's `OAuthAuthorizationServerProvider`
  is the remaining piece, and `tests/python/test_contract_coverage.py` records
  it as owned by #18 rather than pretending it is decided.

HTTP auth is applied only to `mcp`: `agent-mcp` runs on stdio and has no HTTP
surface at all.
