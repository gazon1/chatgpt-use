#!/usr/bin/env python3
"""Prepare an automatic release from conventional commits since the last tag.

Prints the new tag after bumping every version file, or nothing when no commit
is releasable. An explicit version argument (`prepare-release.py 0.2.0`) wins
over the commit-based bump: that is the path a maintainer takes. The bump
policy is: feat -> minor, fix -> patch, and a breaking
change (`feat!:` or `fix!:`) -> minor as well, because the project is still 0.x
and a 1.0.0 would claim a compatibility promise it has not made yet; decide
about the major bump when the project reaches 1.0.0. Everything else is ignored,
which also skips the bot's own chore(release) commits. CI commits, tags and
pushes.

The Python package is the version authority (issue #7): the released wheel
carries `src/chatgpt_use/__init__.py`, and the contract snapshot and the help
snapshot carry the version from there instead of keeping one of their own.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

TAG_PREFIX = "v"
# Only commits touching these paths count; empty means the whole repository.
RELEASE_PATHS = []
# The file that holds the version: the Python package. The release reads the
# current version from here and bumps it here.
VERSION_SOURCE = "src/chatgpt_use/__init__.py"
# (file, regex with the version as group 2, expected number of matches).
# `{version}` is the version the file must hold right now: the patterns name
# the places that carry it, so a file that does not carry it where it must is
# caught instead of rewritten. A file is listed once.
VERSION_FILES = [
    (VERSION_SOURCE, r'(__version__ = ")({version})', 1),
    # The contract snapshot is maintained by hand and held to the code by the
    # test suite, so only the version can be stale here.
    # The recorded MCP example keeps the version it was recorded with and is
    # not one of these three.
    ("docs/contract/contract.json", r'("version": ")({version})', 3),
    ("docs/contract/help.txt", r"(chatgpt-use )({version})", 1),
]
RELEASABLE = re.compile(r"^(feat|fix)(\([^)]*\))?(!)?: ")


def git(*args):
    """`git` without the caller's `GIT_*`: the tags and the log belong to the
    repository this script runs in.

    A git hook (or any script that exported them) points `GIT_DIR` at *its*
    repository, and `git` would then read that one instead of the checkout the
    release is prepared from.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.check_output(("git", *args), text=True, env=env)


def _current_version():
    """The version the Python package carries: the authority after the cutover."""
    text = Path(VERSION_SOURCE).read_text(encoding="utf-8")
    match = re.search(r'__version__ = "([^"]+)"', text)
    if not match:
        raise SystemExit(f"{VERSION_SOURCE} does not define __version__")
    return match.group(1)


def main():
    stable = re.compile(re.escape(TAG_PREFIX) + r"(\d+)\.(\d+)\.(\d+)$")
    tags = git("tag", "--list", TAG_PREFIX + "*", "--sort=-version:refname").split()
    released = [tag for tag in tags if stable.match(tag)]
    current = _current_version()
    if released:
        latest = released[0]
        if current != latest[len(TAG_PREFIX) :]:
            raise SystemExit(
                f"{VERSION_SOURCE} says {current}, but the last tag is {latest}: "
                "the version authority and the tags disagree"
            )
        base = latest[len(TAG_PREFIX) :]
    else:
        # No release yet: the version in the package is the base, and every
        # commit counts.
        latest = None
        base = current
    # An explicit version wins (a maintainer releases a chosen version); without
    # one the version comes from the releasable commits since the last tag.
    if len(sys.argv) > 1:
        version = sys.argv[1]
        if not stable.match(TAG_PREFIX + version):
            raise SystemExit(f"not a release version: {version}")
    else:
        log = ["log", "--no-merges", "--format=%s"]
        if latest is not None:
            log.append(latest + "..HEAD")
        if RELEASE_PATHS:
            log += ["--", *RELEASE_PATHS]
        subjects = [RELEASABLE.match(line) for line in git(*log).splitlines()]
        subjects = [match for match in subjects if match]
        if not subjects:
            return
        major, minor, patch = map(int, base.split("."))
        if any(match.group(1) == "feat" or match.group(3) for match in subjects):
            minor, patch = minor + 1, 0
        else:
            patch += 1
        version = f"{major}.{minor}.{patch}"
    if (TAG_PREFIX + version) in tags:
        raise SystemExit(f"tag for {version} already exists")
    # Every file is checked before any of them is written: a file that does
    # not carry the version must leave the others untouched, or the next run
    # finds a tree that is half bumped.
    updates = []
    for name, template, count in VERSION_FILES:
        path = Path(name)
        text = path.read_text(encoding="utf-8")
        pattern = template.replace("{version}", re.escape(current))
        found = re.findall(pattern, text, re.M | re.S)
        if len(found) != count or any(item[1] != current for item in found):
            raise SystemExit(f"{name}: expected version {current} x{count}, found {found!r}")
        updates.append(
            (path, re.sub(pattern, lambda m: m.group(1) + version, text, flags=re.M | re.S))
        )
    for path, text in updates:
        path.write_text(text, encoding="utf-8")
    print(TAG_PREFIX + version)


if __name__ == "__main__":
    main()
