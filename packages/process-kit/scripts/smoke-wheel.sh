#!/usr/bin/env bash
# Install the built wheel into an isolated environment and run it from there -
# the way a consumer gets it, not the way the source tree runs it.
#
# The package's runtime dependency is Trio, so the environment is NOT empty:
# the wheel must bring its declared runtime graph with it, and the runs below
# must work with THAT environment and not with the checkout's.
#
# The runs use the DIRECT CHILD strategy on purpose: the tree strategy needs
# a writable cgroup v2 hierarchy, and a CI machine does not have to have one.
# The wheel's promise is that it installs, imports and runs a child - not that
# the machine running it can own a whole process tree.
#
# The SDIST is checked too: a consumer who has no git installs the source
# distribution, so a package that cannot be built out of it cannot be
# installed at all. The sdist is checked for the sources and the metadata
# it has to carry, installed into a second and separate environment, and a
# real child is run from there.
set -euo pipefail

cd "$(dirname "$0")/.."

export TMPDIR="${TMPDIR:-${XDG_CACHE_HOME:-$HOME/.cache}/process-kit-tmp}"
mkdir -p "$TMPDIR"
work="$(mktemp -d "$TMPDIR/smoke-wheel.XXXXXX")"
# Leave the directory before it is removed: some shells refuse to delete the
# working directory.
trap 'cd / && rm -rf "$work"' EXIT

echo "building the wheel and the sdist"
uv build --out-dir "$work/dist" >/dev/null
wheel="$(ls "$work"/dist/*.whl)"
sdist="$(ls "$work"/dist/*.tar.gz)"

echo "installing the wheel into an isolated environment"
uv venv "$work/venv" >/dev/null
export VIRTUAL_ENV="$work/venv"
# The runtime graph comes from the uv cache; when the cache does not hold the
# wheels, they are installed from the index. Either way the DECLARED runtime
# graph is what gets installed.
if ! uv pip install --offline "$wheel" >/dev/null; then
  echo "the runtime graph is not in the uv cache; installing it from the index" >&2
  uv pip install "$wheel" >/dev/null
fi

# Outside the checkout: the package must not need the source tree.
cd "$work"
echo "importing the installed package"
uv run --active --no-project python -c '
import process_kit

assert process_kit.__all__, process_kit.__all__
print(process_kit.CommandSpec("true").argv)
'

echo "running a real child from the installed package"
uv run --active --no-project python -c '
import sys

import trio

from process_kit import CommandSpec, DirectChild, ProcessPolicy, StreamMode, run


async def main() -> None:
    result = await run(
        CommandSpec(sys.executable, ("-c", "import sys; sys.stdout.write(sys.argv[1])", "installed")),
        ProcessPolicy(
            strategy=DirectChild(),
            timeout=30.0,
            streams=StreamMode.CAPTURED,
        ),
    )
    assert result.stdout == b"installed", result
    assert result.complete, result


trio.run(main)
print("the wheel installs and runs")
'

echo "checking the sdist carries the sources and the metadata"
"$VIRTUAL_ENV/bin/python" - "$sdist" <<'PY'
import sys
import tarfile

with tarfile.open(sys.argv[1]) as archive:
    names = archive.getnames()

for wanted in ("PKG-INFO", "pyproject.toml", "README.md", "LICENSE"):
    assert any(name.endswith(wanted) for name in names), wanted

for source in ("__init__.py", "command.py", "result.py", "runner.py", "supervision.py"):
    assert any(name.endswith("src/process_kit/" + source) for name in names), source
PY

echo "installing the sdist into another isolated environment"
uv venv "$work/venv-sdist" >/dev/null
export VIRTUAL_ENV="$work/venv-sdist"
if ! uv pip install --offline "$sdist" >/dev/null; then
  uv pip install "$sdist" >/dev/null
fi

echo "running a real child from the package built out of the sdist"
uv run --active --no-project python -c '
import sys

import trio

from process_kit import CommandSpec, DirectChild, ProcessPolicy, StreamMode, run


async def main() -> None:
    result = await run(
        CommandSpec(sys.executable, ("-c", "import sys; sys.stdout.write(sys.argv[1])", "sdist")),
        ProcessPolicy(
            strategy=DirectChild(),
            timeout=30.0,
            streams=StreamMode.CAPTURED,
        ),
    )
    assert result.stdout == b"sdist", result
    assert result.complete, result


trio.run(main)
print("the sdist installs and runs")
'
