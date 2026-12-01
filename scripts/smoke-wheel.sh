#!/usr/bin/env bash
# Install the built wheel into an isolated environment and run the command it
# generates — the way a user gets it, not the way the source tree runs it.
#
# The runtime dependencies come from the uv cache (`--offline`), so the check
# needs no network. Run `uv sync --locked` once before it, so the cache holds
# the runtime graph.
#
# The environment lives outside the checkout and the command is invoked from
# there, so a missing package resource or a stray relative path fails here
# instead of on a user's machine.
set -euo pipefail

cd "$(dirname "$0")/.."

export TMPDIR="${TMPDIR:-${XDG_CACHE_HOME:-$HOME/.cache}/chatgpt-use-tmp}"
mkdir -p "$TMPDIR"
work="$(mktemp -d "$TMPDIR/smoke-wheel.XXXXXX")"
# Leave the directory before it is removed: some shells refuse to delete the
# working directory.
trap 'cd / && rm -rf "$work"' EXIT

echo "building the wheel"
uv build --out-dir "$work/dist" >/dev/null
wheel="$(ls "$work"/dist/*.whl)"

echo "installing the runtime graph from the uv cache"
uv export --locked --no-dev --no-emit-project --no-hashes \
  --format requirements-txt --output-file "$work/requirements.txt" >/dev/null
uv venv "$work/venv" >/dev/null
export VIRTUAL_ENV="$work/venv"
if ! uv pip install --offline -r "$work/requirements.txt" >/dev/null; then
  echo "the runtime graph is not in the uv cache; run 'uv sync --locked' first" >&2
  exit 1
fi
uv pip install --offline --no-deps "$wheel" >/dev/null

# Outside the checkout: the command must not need the source tree.
cd "$work"
echo "running the installed command"
version="$(uv run --active --no-project chatgpt-use --version)"
echo "$version"
uv run --active --no-project chatgpt-use --help >/dev/null

# The console script and the package metadata must agree.
package_version="$(uv run --active --no-project python -c \
  'import importlib.metadata as m; print(m.version("chatgpt-use"))')"
test "$version" = "chatgpt-use $package_version"

# The packaged skill is a runtime resource, not documentation.
uv run --active --no-project python -c \
  'import pathlib, chatgpt_use; p = pathlib.Path(chatgpt_use.__file__).parent / "skill" / "SKILL.md"; assert p.is_file(), p'

echo "the wheel installs and the command works"
