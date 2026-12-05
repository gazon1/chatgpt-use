#!/bin/sh
# Run the page probes against DOM fixtures of each known ChatGPT renderer
# (scripts/dom-fixtures.mjs). Offline: jsdom, never chatgpt.com.
#
# Two sets are checked against the same fixtures: the checked-in baseline
# (scripts/probe-js, byte-for-byte the probes the retired Rust reference used,
# so a divergence from the pinned behaviour shows up as a failing fixture) and
# the Python port (src/chatgpt_use, dumped to build/probe-js-py).
#
# The dependency graph is pinned: scripts/dom/package-lock.json holds the
# exact tree, and `npm ci` installs that tree — nothing else. The node
# version is pinned by mise.toml.
set -eu
cd "$(dirname "$0")/.."
DEPS=build/dom-check
# The lockfile is authoritative: the installed tree is reused only while it
# still matches the lockfile, so a changed package.json/package-lock.json
# never leaves the probes running against stale dependencies. The key is the
# hash of the lockfile itself, computed with git (always present here).
LOCK_KEY=$(git hash-object scripts/dom/package-lock.json)
mkdir -p "$DEPS"
if [ ! -d "$DEPS/node_modules/jsdom" ] ||
  [ "$(cat "$DEPS/.lock-key" 2>/dev/null || true)" != "$LOCK_KEY" ]; then
  cp scripts/dom/package.json scripts/dom/package-lock.json "$DEPS/"
  npm ci --silent --no-audit --no-fund --prefix "$DEPS" >/dev/null
  printf '%s\n' "$LOCK_KEY" > "$DEPS/.lock-key"
fi
cp scripts/dom-fixtures.mjs "$DEPS/dom-fixtures.mjs"
uv run --locked python scripts/dump_probe_js.py build/probe-js-py >/dev/null
echo "== checked-in baseline probes =="
node "$DEPS/dom-fixtures.mjs" scripts/probe-js
echo "== Python port probes =="
node "$DEPS/dom-fixtures.mjs" build/probe-js-py
