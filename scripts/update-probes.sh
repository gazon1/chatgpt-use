#!/bin/sh
# Refresh the checked-in page probes (scripts/probe-js) from the Rust source of
# truth (src/channel.rs). This is the only step that needs cargo; the DOM
# harness itself (scripts/check-dom.sh) runs on node alone.
#
# Run it when a probe changes, and commit the result: the checked-in probes
# are what the harness and the Python tree read.
set -eu
cd "$(dirname "$0")/.."
cargo test --quiet dump_probe_js -- --ignored >/dev/null
cp target/probe-js/*.js scripts/probe-js/
echo "refreshed $(ls scripts/probe-js | wc -l) probes in scripts/probe-js"
