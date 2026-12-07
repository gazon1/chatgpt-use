# The FastMCP spike (issue #64)

PrefectHQ `fastmcp` measured against the product's invariants. The decision
is in [ADR 0002](../../docs/adr/0002-fastmcp-spike.md); this directory is the
evidence behind it.

## The two prototypes

- `prototype.py` — the first one: the OLD frozen wire kept, with FastMCP's
  classes wrapped around it (a `Tool` subclass, a middleware, an HTTP
  stack). It answers the old contract exactly where FastMCP allows it, and it
  needs an adapter everywhere else. 192 lines of code.
- `native.py` — the second one: FastMCP's public API from the start. No
  `Tool` subclass, no `to_mcp_tool` override, no middleware, no own
  transport. The tools are functions, the arguments are the project's own
  Pydantic models, and the framework does the protocol. 242 lines of code, and it
  covers BOTH servers.

The first prototype is not deleted: it is the measurement that shows what the
contract-shaped approach costs.

## The two test files

- `test_native.py` — the invariants, measured on the raw wire: a real
  subprocess on stdio (the catalog, the schema, the envelope, the progress
  notifications, the cancellation reaching the owner of the operation) and an
  ASGI client on HTTP (the catalog, the profiles, the token, the body limit,
  the call cap, the mounting into another ASGI app).
- `test_spike.py` — the OLD contract, measured: three `xfail(strict=True)`
  cases are the three places where FastMCP cannot answer it (the initialize
  capabilities, the protocol-version fallback and the `-32700` framing).

## Running it

```bash
mise run spike-fastmcp
```

The spike has its OWN project (`pyproject.toml`), its OWN lock file
(`uv.lock`) and its OWN venv (`.venv`, not committed): a measurement is
only a measurement if it can be repeated, and the product's lock file must
not carry a dependency the product does not have.

The pins are exact on purpose — `fastmcp==4.2.7`, `httpx==0.29.0`,
`pytest==9.2.0`. A range would make the measurement a function of the day
it was taken.

The suite is green by construction: where FastMCP cannot answer the old
contract, the test is marked `xfail(strict=True)` with the reason, so the
day FastMCP can, the suite says so.

## What it found

| The product promises | FastMCP-native |
| --- | --- |
| `agent-mcp` is exactly `ask/status/resume/cancel` | yes |
| the remote server publishes only its profile's tools | yes |
| a cancellation reaches the owner of the operation | yes: the request's scope is cancelled, the runner's flag is set, the process ends |
| one ChatGPT operation at a time | not the MCP layer's job — the request layer owns it |
| an ambiguous send is never retried | yes: FastMCP does not retry a tool call |
| the HTTP body size limit | yes: `max_request_body_size` |
| the number of calls in flight | ours: an `anyio` limiter either way |
| authentication | yes: `StaticTokenVerifier` (the `?token=` form stays ours) |
| no tool leaks between profiles | yes: the catalog is the profile's |
| shutdown leaves no orphan | yes: the framework's lifespan closes the transport |

And the costs: 25 runtime packages (about 17 MB), the lifespan has to be
run when the app is mounted into another one, and the wire changes where the
old contract froze the error format, the capabilities, the version fallback
and the schema spelling.
