#!/bin/sh
# Release chatgpt-use: bump the Python version, run the gates, tag, and let
# release-python.yml publish the wheel and the sdist to PyPI.
#   scripts/release.sh 0.1.0            # real release
#   scripts/release.sh 0.1.0 --dry-run  # preflight + tests + bump diff, then revert
#
# The repository is the checkout's own origin (never a hardcoded owner), and the
# upstream plugin marketplace is only synced when CHATGPT_USE_MARKETPLACE names
# it: this fork must not publish to the upstream by accident.
set -eu
run_ok() {  # run_ok <run-id>: wait until the run completes (gh run watch can drop on a network error), then require success
  _r=$1; shift
  until [ "$(gh run view "$_r" "$@" --json status -q .status 2>/dev/null)" = completed ]; do gh run watch "$_r" "$@" >/dev/null 2>&1 || sleep 15; done
  [ "$(gh run view "$_r" "$@" --json conclusion -q .conclusion)" = success ]
}
V=${1:?usage: scripts/release.sh <version> [--dry-run]}
DRY=${2:-}
MARKETPLACE=${CHATGPT_USE_MARKETPLACE:-}
cd "$(dirname "$0")/.."

[ "$(git rev-parse --abbrev-ref HEAD)" = main ] || { echo "error: not on main" >&2; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "error: working tree not clean" >&2; exit 1; }
git pull -q --ff-only
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] || { echo "error: main differs from origin/main" >&2; exit 1; }
git ls-remote --exit-code --tags origin "v$V" >/dev/null && { echo "error: v$V already exists" >&2; exit 1; }

# The Python package is the version authority (issue #7): the script bumps it
# and the contract snapshot that names it.
python3 scripts/prepare-release.py "$V"
mise run check
git --no-pager diff --stat
if [ "$DRY" = --dry-run ]; then
  git --no-pager diff
  git checkout -q -- .
  echo "dry run: v$V would be committed, tagged and published to PyPI; reverted"
  exit 0
fi

git commit -qam "chore(release): v$V"
git tag "v$V"
# The commit and the tag go out together: a tag without its commit leaves
# main behind the release.
git push -q --atomic origin HEAD:refs/heads/main "refs/tags/v$V"
echo "waiting for release-python on v$V..."
SHA=$(git rev-parse HEAD)
RUN=
for _ in $(seq 30); do
  # The tag push is the run: match the commit, not a branch name.
  RUN=$(gh run list -w release-python.yml -e push -L 20 --json databaseId,headSha \
    -q ".[] | select(.headSha == \"$SHA\") | .databaseId" | head -1)
  [ -n "$RUN" ] && break
  sleep 5
done
[ -n "$RUN" ] || { echo "error: no release-python run for v$V" >&2; exit 1; }
run_ok "$RUN" || { echo "error: release-python run $RUN failed" >&2; exit 1; }
echo "published chatgpt-use $V to PyPI"
echo "  uvx chatgpt-use@$V --help"
echo "  uv tool install chatgpt-use"

# The marketplace sync is opt-in: the upstream marketplace is not this fork's.
if [ -n "$MARKETPLACE" ]; then
  gh workflow run auto-sync-versions.yml -R "$MARKETPLACE"
  sleep 5
  RUN=$(gh run list -R "$MARKETPLACE" -w auto-sync-versions.yml -e workflow_dispatch -L 1 --json databaseId -q '.[0].databaseId')
  run_ok "$RUN" -R "$MARKETPLACE" && echo "marketplace synced" || echo "warn: marketplace sync run $RUN failed; the hourly run will retry"
fi
