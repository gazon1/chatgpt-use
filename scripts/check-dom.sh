#!/bin/sh
# Run the page probes against DOM fixtures of each known ChatGPT renderer
# (scripts/dom-fixtures.mjs). Offline: jsdom, never chatgpt.com.
#
# The probes are checked in (scripts/probe-js), so this harness needs node and
# npm only — no cargo, no Rust build. `scripts/update-probes.sh` refreshes the
# checked-in copies from the Rust source of truth.
#
# The dependency graph is pinned: scripts/dom/package-lock.json holds the
# exact tree, and `npm ci` installs that tree — nothing else. The node
# version is pinned by mise.toml.
set -eu
cd "$(dirname "$0")/.."
DEPS=target/dom-check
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
node "$DEPS/dom-fixtures.mjs" scripts/probe-js
