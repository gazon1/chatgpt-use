#!/bin/sh
# Run the page probes against DOM fixtures of each known ChatGPT renderer
# (scripts/dom-fixtures.mjs). Offline: jsdom, never chatgpt.com.
# Both probe sets are checked against the same fixtures: the Rust reference
# (src/channel.rs) and the Python port (src/chatgpt_use).
# Needs node + npm; jsdom is installed once under target/dom-check.
set -eu
cd "$(dirname "$0")/.."
cargo test --quiet dump_probe_js -- --ignored >/dev/null
uv run --locked python scripts/dump_probe_js.py target/probe-js-py >/dev/null
DEPS=target/dom-check
if [ ! -d "$DEPS/node_modules/jsdom" ]; then
  mkdir -p "$DEPS"
  npm install --silent --no-audit --no-fund --prefix "$DEPS" jsdom@26 >/dev/null
fi
cp scripts/dom-fixtures.mjs "$DEPS/dom-fixtures.mjs"
echo "== Rust reference probes =="
node "$DEPS/dom-fixtures.mjs" target/probe-js
echo "== Python port probes =="
node "$DEPS/dom-fixtures.mjs" target/probe-js-py
