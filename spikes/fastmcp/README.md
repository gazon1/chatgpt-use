# The FastMCP spike (issue #64)

PrefectHQ `fastmcp` measured against the frozen contract
(`docs/contract/contract.json`). The decision is in
[ADR 0002](../../docs/adr/0002-fastmcp-spike.md); this directory is the
evidence behind it.

## What is here

- `prototype.py` — the same servers the project has, rebuilt on FastMCP: the
  stdio server (`ask/status/resume/cancel`) and the remote HTTP server (the
  local tools), with the project's own Pydantic argument models, the token
  gate, the body limit and the path alias kept around FastMCP.
- `test_spike.py` — the measurements: raw JSON-RPC over a real subprocess on
  stdio, and an ASGI client on HTTP.

## Running it

```bash
uv venv --clear spikes/fastmcp/.venv --python 3.12
uv pip install --python spikes/fastmcp/.venv/bin/python -e . fastmcp==4.2.7 httpx==0.29.0 pytest==9.2.0
spikes/fastmcp/.venv/bin/python -m pytest -c spikes/fastmcp/pytest.ini spikes/fastmcp
```

or `mise run spike-fastmcp`, which does the same. The pins live in
`mise.toml`, in that task: they are not in a requirements file, because
osv-scanner resolves a requirements file by expanding the extras and
FastMCP's extras make that resolver loop.

The suite is green by construction: where FastMCP cannot answer the frozen
contract, the test is marked `xfail(strict=True)` with the reason, so the day
FastMCP can, the suite says so.

## What it found

| The contract asks for | FastMCP 4.2.7 |
| --- | --- |
| `-32602` with the contract's exact message | yes, but only from a middleware: an error raised inside a tool is masked into an `isError` result |
| the exact tool schemas | yes, with a `Tool` subclass that overrides `to_mcp_tool` |
| the envelope as text and as `structuredContent` | yes |
| `-32700` for a line that is not JSON | no: the SDK's stdio transport drops the line |
| the handshake the contract freezes | no: more capabilities, and the SDK's newest version as the fallback |
| the remote server's auth, body limit and cap | yes, but they stay ours, and FastMCP's app needs its lifespan run |
