# The MCP servers: transport, auth, and the divergences

Two servers, deliberately different:

| Entry point | Called by | Transport | Tools |
|---|---|---|---|
| `agent-mcp` | an agent (Codex, Claude Code, …) | stdio, newline-delimited JSON-RPC | `ask`, `status`, `resume`, `cancel` only |
| `mcp` | ChatGPT, through a tunnel | HTTP, Streamable HTTP (FastMCP) | the configured local project tools |

`agent-mcp` never gains a local shell or filesystem tool. That is the boundary
issue #18 names, and `tests/python/test_init.py` and
`tests/python/test_mcp_remote.py` both assert it.

## The transport is FastMCP's

Both servers run on FastMCP 4 (ADR 0002, issues #91 and #92): the protocol,
the transport, the handshake, the tool registration, the validation of the
arguments, the progress notifications and the static bearer are the
framework's. What is ours is the product's own: the tools and their argument
models, the executor, the read-only refusal, the limits that bound memory, the
call cap, the OAuth server and the process layer (uvicorn, the signal
ownership, the shutdown policy).

The hand-written MCP SDK adapter — the stdio framing shim, the catalog
builder, the schema normaliser, the argument-error mapping, the dispatch and
its error plumbing, the protocol-version pinning, the token gate, the path
alias — is gone. `mcp` stays in the dependency graph because FastMCP is a layer
on top of it: the framework is the protocol implementation UNDER us.

### `mcp`: Streamable HTTP over ONE url

The remote server is FastMCP's `http_app(path="/mcp", json_response=True,
stateless_http=True, max_request_body_size=MAX_BODY_BYTES)`, served by
uvicorn. The `/` alias the old SDK app published is gone: a client is told
one url, and the startup banner prints that one.

### Documented divergences from the frozen wire

`docs/contract/contract.json` → `mcp.http_server` was transcribed from the Rust
reference, which speaks a plain one-request-per-POST JSON-RPC 2.0 wire.
FastMCP's transport does not reproduce every line of it. The divergences are
transport behaviour, not tool behaviour, and a compliant MCP client tolerates
both:

| Wire detail | Rust reference | The port, on FastMCP | Why it is acceptable |
|---|---|---|---|
| A notification (no `id`) | `204`, no body | `202`, no body | Both are "accepted, no response". 202 is the more literal reading of HTTP. |
| A body that is not JSON | `200` with a JSON-RPC `-32700` body | `400` with the same `-32700` code | The framework's request-body validation answers a malformed *HTTP request* as a bad request. The JSON-RPC code is still there. |
| `initialize` protocol version | always `2024-11-05` | negotiated: the client's own version when the server speaks it, otherwise the server's latest | The framework owns negotiation; the client and server agree on a version both speak. |
| The initialize capabilities | the contract's fixed set | the framework's (`logging`, `prompts`, `resources`, `tools.listChanged`) | A client must tolerate a server that offers more. |
| Endpoint path | `POST /` and `POST /mcp` | `POST /mcp` only | The alias existed to serve a second url; one url is published now, and the contract lists it. |
| An unknown path | `404` with `{"error":"not found"}` | `404` with a plain-text `Not Found` | The status is what a client acts on, and that body was never a JSON-RPC one. |
| A request that does not match the method | `-32600` for a missing `method` | `-32602`; the port's `-32600` is the body-too-large refusal | The framework validates the message against its own model before a handler sees it, and `-32602` is the code it writes for a request that does not fit. It is a reserved code either way. |
| Bad arguments to a tool | a JSON-RPC `-32602` | a TOOL error (`isError: true`), with the framework's validation text and no `structuredContent` | The framework validates the arguments and reports them as the answer of the call. A client that branches on `isError` sees them. The refusal never reaches the executor, so the product's two-view envelope is not filled in: the answer is the framework's, and it is text. |
| A line that is not JSON, on stdio | `-32700 parse error`, and the server keeps reading | the line is dropped | The transport is the framework's; a client that sends garbage is not a consumer we serve. |
| The `401` body | a JSON-RPC `-32000` envelope | the framework's: an empty body with `WWW-Authenticate: Bearer` when no token was presented, `{"error": "invalid_token", ...}` when one was presented and refused | The framework's is an HTTP answer about HTTP. In OAuth mode the body is still ours, because the gate there is ours. |

The contract now describes the PORT's wire: `contract.json` → `mcp.http_server`
is what this server answers, and `tests/python/test_mcp_http_contract.py`
decides it from outside the process — one raw POST per JSON-RPC message to a
real socket, with no MCP client in between. The table above is the history of
the difference; `docs/contract/BASELINE.md` records the same difference next
to the other places where the port is not the reference.

Token mode is the framework's gate (`StaticTokenVerifier`): it accepts
`Authorization: Bearer <token>` and answers `401` itself. The `?token=` form
is ours and stays: a small ASGI wrapper in front of the framework's app turns
the query string into the bearer header, because some connectors cannot send a
header.

The gate is also asked **before** the body is read. The framework's own gate
lives inside the transport, and the transport is what reads bodies — so a
request whose token was refused used to have its body read and buffered
first, and a client with no token could take every body slot and hold it
with a body that dribbles. The same verifier and the same `401`, one step
further out (`StaticTokenGate` in `remote.py`), answer in front of the
reader: a refused request never takes a slot. The framework's gate still
guards the route behind it.

And only the MCP route has a body to read: a POST to any other path is the
router's business, so it takes no body slot and its body is never read. A
client with no token cannot hold the slots of `/mcp` with slow POSTs to a url
that does not exist.

The **tool surface** is the contract's and is fixture-tested:
`tests/python/test_mcp_remote.py` drives the server with the official SDK
client over the real transport and compares the catalog, the descriptions, the
input schemas, the result shape (`tools.mcp_result`: one text block plus
`isError`) and the read-only refusal sentence against `contract.json`. It also
pins what the migration changed for a CLIENT: an optional argument the caller
left out takes its default, an explicit `null` and an argument of the wrong
type are tool errors, a missing required argument is a tool error, and the
handshake negotiates a version the contract names.

### `agent-mcp`: the four tools, and nothing else

`adapters/mcp/server.py` is a FastMCP server with exactly four tools — `ask`,
`status`, `resume`, `cancel` — served on stdio by the framework's own
transport. The tools are functions, and their arguments are the project's own
Pydantic models: the schema the caller reads is generated from the model the
request is validated with, so there is no second description of the arguments
to drift. `test_mcp_protocol.py` compares that generated catalog with
`contract.json`.

The runner contract is unchanged: the runner is the browser channel, it
blocks, and it polls a flag to stop the operation it OWNS. The flag is set in
the `finally` of the call, when the request's scope is cancelled, so the
runner's own subprocess dies with it — the framework cancels the request, the
project's code stops the work.

## Authentication

- **Token mode (default).** `--token`, else the token `chatgpt-use init` wrote
  to `~/.chatgpt-use/auth.json`. The gate is the framework's
  (`StaticTokenVerifier`): it looks the token up in a table of the one token
  the server was started with — a hash lookup over the whole value, not a
  byte-by-byte early return. The `?token=` form is compared in constant time
  (`hmac.compare_digest`) by the wrapper that turns it into the bearer header,
  because a tunnel puts this on the open internet and a byte-by-byte early
  return is a timing oracle. No token configured means the server accepts every
  request, which is the contract's `auth.no_token_configured` case. The token
  is checked **before** the body is read, so a refused request never takes a
  body slot.
- **OAuth mode** (`--auth-mode oauth`). The server serves the contract's
  `oauth` section as an OAuth 2.1 authorization server with the
  authorization-code grant and PKCE (S256 only):

  | Route | What it does |
  |---|---|
  | `GET /.well-known/oauth-authorization-server` | the discovery document |
  | `GET /.well-known/oauth-protected-resource` | the protected-resource metadata |
  | `POST /register` | dynamic client registration (RFC 7591) |
  | `GET /authorize` | the authorization form |
  | `POST /authorize` | the form submission: a code, or `access_denied` |
  | `POST /token` | the code for an access token |

  The **shared secret is the authorization form's password**, not a bearer
  token: the form asks for it, and the wrong one is refused. The bearer is the
  access token the server issues (one hour long); the shared secret does not
  open the MCP route in this mode, and `?token=` is not accepted either — a
  token in a URL lands in every proxy log on the path.

  The **issuer is an address the OPERATOR configures**, never one the
  request carries. `CHATGPT_USE_PUBLIC_URL` names the canonical address of a
  server that is not local (a tunnel, a reverse proxy), and it is published as
  it is. Without it the server is local, and its issuer is the address it
  binds: `http://localhost:8788`.

  A request's own `Host` and `X-Forwarded-Proto` headers publish nothing: a
  client that could name the issuer could point the discovery document at an
  address it chose. A reverse proxy's forwarding headers are believed only
  when the request came from a proxy named in `CHATGPT_USE_TRUSTED_PROXIES`
  AND the host it forwards is named in `CHATGPT_USE_ALLOWED_HOSTS`. A request
  that names a host nobody allowed is refused where the issuer is published
  (the discovery and the protected-resource documents) with `400`. The tools
  route is NOT host-checked: it is reached through the very tunnel whose host
  the operator may not be able to enumerate, and it publishes no issuer.

  The **trust is decided by the server, not by uvicorn**. Uvicorn's own
  proxy-header middleware is off (`proxy_headers=False` in `build_server`):
  it rewrites the peer address into the address the client claims, and the
  decision would then be made about the client instead of the proxy. The
  server reads `X-Forwarded-Proto` and `X-Forwarded-Host` itself, and only
  after the PEER — the address the connection came from — is found in
  `CHATGPT_USE_TRUSTED_PROXIES`. `forwarded-allow-ips="*"` is not used: it
  would believe the forwarding headers of every client on the internet.

  A **token is bound to a resource** (RFC 8707). This server serves two: its
  canonical address and the `/mcp` path of it — the tools are served at
  `/mcp`, and the address without a path is kept for the tokens that were
  issued for it. The MCP route accepts a token only for one of them, so an
  authorization request that names any other resource is refused with
  `invalid_request`, a token that carries no binding at all is refused as
  well, and a refresh keeps the binding of the token it refreshes.

  Every OAuth endpoint refuses a **body over 4 MiB before the body is read** —
  the authorization form included, since it is the one endpoint an
  unauthenticated client may POST to. The limit is the MCP SDK's own, and it
  counts the declared length AND the bytes that arrive, so a chunked body
  without a `Content-Length` is refused too.

  The state is **process-local**: clients and codes do not survive a restart
  (the contract says so). A code lives ten minutes, an access token an hour.

  The **registry of registered clients is bounded**: at most 64 clients are
  held at a time (`oauth.registration_limits.max_registered_clients`), a
  registration that arrives when the registry is full is refused with
  `temporarily_unavailable` and the status 503 (the capacity is
  decided in the provider's own critical section, so every request gets
  the same answer), and a registration nobody
  comes back to for an hour expires, so an abandoned registration frees its
  slot. The registration endpoint is reachable without the shared secret, so
  without these bounds it would be a way to make the server grow without end.

  A **refresh token is single-use**: the exchange spends it and issues a new
  access token together with a new refresh token. A token that was already
  spent — including one that two requests present at the same time — is
  refused with `invalid_grant`, so a replay never yields a second set of
  credentials.

  The mode **needs the shared secret**: without one the server refuses to
  start — one `error:` line on stderr, exit 1, and no port bound. An
  authorization form with an empty password would be an open door, so the
  server fails closed instead.

HTTP auth is applied only to `mcp`: `agent-mcp` runs on stdio and has no HTTP
surface at all.

## What the server will not do for you

Two limits are the caller's to respect. Both are honest statements about the
design, not bugs waiting to be fixed.

### `?token=` is an infrastructure-level leak

`contract.json` → `mcp.http_server.auth` fixes two ways to present the token:
`Authorization: Bearer <token>`, and `?token=<token>` in the query string. The
query form exists because some connectors cannot send a header. It is also
strictly less safe, and the server cannot fix that:

- **A query string is written down in places a header is not.** The browser
  keeps it in history and in the address bar. Cloudflare Tunnel, nginx and
  every other reverse proxy log the full request URI by default — so the token
  lands in *their* logs, on disk, in someone else's retention window.
- **`access_log=False` on uvicorn protects uvicorn's log and nothing else.**
  It is set deliberately (`serve_http`), and it is not the protection it looks
  like: the tunnel in front of the server has its own access log, and this
  server cannot reach into it.
- **`_install_token_redaction` covers in-process loggers only.** It rewrites the
  literal secret in records from `uvicorn*`, `mcp` and `starlette` — a
  traceback or a 401 that quotes the URL. A log written by another process
  before the request arrives here is out of reach.

So: **prefer `Authorization: Bearer`** wherever the connector supports it. When
the query form is the only option, treat the token as having been published to
every log on the path:

1. **Scrub the query string in the tunnel's log.** Cloudflare Tunnel, nginx and
   Caddy can all be configured to log the path without the query. Do that
   before exposing the server, not after.
2. **Rotate the token if a log may have caught it.** `chatgpt-use init` writes
   a fresh one to `~/.chatgpt-use/auth.json`; `--token` takes one you chose.
   Restart the server after rotating — the value is read once at startup.
3. **Restrict the token's reach.** It is one shared secret with no scopes and
   no expiry. On the read-only profile it can read the workspace. On
   `--profile full` it can **change files** — `write_file` and `edit_file` are
   auto-approved, because a remote caller has nobody to ask — and with
   `--permission-mode dangerous` it is a shell on the machine. `safe` and
   `trusted` gate `bash` only; they do not protect files. Tunnel the full
   profile only on a host you would hand a terminal to.

The startup banner says `auth: Bearer token required` or `auth: NONE`. It does
not claim the token is safe to put in a URL, because it is not.

### The size and concurrency limits are the server's, not the network's

`contract.json` → `mcp.http_server.limits`, implemented in `remote.py`:

| Limit | Value | Where |
|---|---|---|
| `max_body_bytes` | 1 MB | `BodyLimit`, the layer that reads the body. Counts bytes as they stream, so a chunked body with no `Content-Length` is caught too. Over the limit: `400` and a JSON-RPC `-32600` body — the request is unparseable as sent. FastMCP's own `max_request_body_size` carries the same number as a backstop, but it can only see a body that was already buffered, so `BodyLimit` keeps the check that bounds the memory. |
| `max_concurrent_bodies` | 8 | `BodyLimit` as well: the slot is taken **before** the body is read and given back when the response is sent, so a slot exists exactly while its body is alive. A POST that cannot get a slot **waits** for one — and waits with its body unread, so it holds no memory; only a POST that finds the queue of waiting requests full is refused with `429` and a `-32000` body. The token is checked before the body is read, so a refused request never takes a slot at all. And only the bodies of the MCP route are counted: a POST to any other path goes to the router unread and takes no slot, so an unknown url cannot be used to hold the bodies of the real one. |
| `max_concurrent_tool_calls` | 8 | One `anyio.CapacityLimiter` per server. A call over the cap **waits** for a slot; it is queued, not refused. |
| argument size | per tool | `maxLength` in the advertised schema (`catalog.ARG_LIMITS`), enforced by the same table. A string over its ceiling is refused before the tool runs. |
| `write_file` content | 150 000 chars / 600 000 bytes | `catalog.WRITE_MAX_CHARS` (the schema) and `catalog.WRITE_MAX_BYTES` (the executor, which counts the UTF-8 bytes it writes). `contract.json` → `tools.limits` publishes both. |

**Why there are two concurrency numbers.** They answer different questions, and
confusing them was a real defect. `max_concurrent_tool_calls` is applied inside
the `tools/call` handler — which is reached only after `BodyLimit` has already
read and buffered the body. So the call cap said nothing about how much request
memory was in flight: N clients could each hold up to 1 MB of body and wait,
and "8 concurrent calls" would still be true.

So the body cap is on the ASGI layer and the call cap is on the work:

- the body cap bounds the **bodies the server holds**: the slot is taken
  before the body is read and given back when the response is sent, so a slot
  exists exactly while its body is alive;
- the call cap bounds the **calls that run**: a caller that got this far asked
  for real work, and a short wait is better than an error it cannot act on.

Both wait rather than refuse, and that is what makes the body cap a bound: a
request that waits for a slot has not read its body yet, so it holds no
memory while it waits. The queue of waiting requests is bounded as well — past
twice the limit the request is refused with `429`, so the server answers
instead of queueing without end.

The body cap is at least as large as the call cap, so a request that was
accepted is never starved of a slot it will never get. A disconnect while
reading releases the slot: the buffer goes out of scope with the frame.

**The body slot is taken before the body is READ.** The limit bounds the
memory the server holds, so a slot has to last exactly as long as the body it
let in: taken before the read, given back when the response is sent. It used
to be the other way round — released as soon as the body was read, while the
body stayed in memory until the request was answered — so the number of bodies
in the server was the number of requests WAITING, and eight long tool calls
held eight bodies with them. Now the ninth request waits for a slot with its
body unread, and it is admitted — and answered — as soon as one is free.

The body limit is on the parse, which is the part that costs memory before any
validation could refuse the call: a schema bound is only reached once the JSON
exists.

### Cancellation reaches the subprocesses

A cancelled workflow sets one event, and every long-running thing polls it:
the shell kills its process group, `git` is killed by the runner, and both grep
backends stop walking. This matters most for `review`, which removes its
worktree in `finally`: a `git` still running against that directory would be
racing the removal.

### A signal stops the server, and its children with it

The server runs INSIDE the CLI's event loop (`remote.serve_http` is async, and
the composition root awaits it), so the lifecycle that owns the process's
SIGTERM also owns the server's task, and the calls in flight.

**One owner per signal.** Uvicorn installs handlers for SIGINT and SIGTERM
when it serves; this process has owners of its own, and two owners for one
signal means one of them is never heard:

| Signal | Owner | What it does |
|---|---|---|
| SIGTERM | the lifecycle coordinator (`infrastructure/lifecycle.py`) | cancels the server task and every call in flight; when the last one is done, the process dies of the signal (exit 143). |
| SIGINT | the server itself | cancels the calls in flight and asks uvicorn to shut down. |

Uvicorn's own signal handling is switched off (`build_server` replaces
`capture_signals` with a no-op), so it never competes for either one.

**Stopping a call takes two things**, and one of them alone is not enough:

- the FLAG stops the CHILD: the shell, git and grep poll it and kill their
  process groups, so nothing is left running after the server is gone;
- the TASK cancellation stops the WAITING: the client is answered, and the
  thread that runs the tool is abandoned.

The calls in flight are registered with the lifecycle (the composition root
passes the coordinator in through a port, because the protocol adapters may not
import the infrastructure layer), and the shutdown waits — bounded — for the
children to be reaped before the process is allowed to go.

**A call that arrives after the shutdown began is refused.** The registry that
holds the calls in flight is stopped for good when the shutdown starts: a
call that registers after that is not queued and not run — it is answered
with the tool error `tools/call: the server is shutting down`. The flag
alone was not enough: the tools that spawn a child poll it, but a
file write polled nothing, so a request that raced the shutdown could still
change the project after the process was told to stop. A `write_file` or an
`edit_file` whose call was cancelled is refused before it writes anything.

`tests/python/test_remote_lifecycle.py` decides this in a SEPARATE PROCESS:
with a long `bash` call in flight, a SIGINT and a SIGTERM each stop the server,
and the child the call started is gone when the server is.

