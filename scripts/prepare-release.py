#!/usr/bin/env python3
"""Prepare an automatic release from conventional commits since the last tag.

Prints the new tag after bumping every version file, or nothing when no commit
is releasable. The bump policy is: feat -> minor, fix -> patch, and a breaking
change (`feat!:` or `fix!:`) -> minor as well, because the project is still 0.x
and a 1.0.0 would claim a compatibility promise it has not made yet; decide
about the major bump when the project reaches 1.0.0. Everything else is ignored,
which also skips the bot's own chore(release) commits. CI commits, tags and
pushes.
"""

import re
import subprocess
from pathlib import Path

TAG_PREFIX = "v"
# Only commits touching these paths count; empty means the whole repository.
RELEASE_PATHS = []
# (file, regex with the version as group 2, expected number of matches).
# `{version}` is the version the file must hold right now: the patterns name
# the places that carry it, so a file that does not carry it where it must is
# caught instead of rewritten. A file is listed once.
VERSION_FILES = [
    ("Cargo.toml", r'\A(.*?^version = ")({version})', 1),
    ("Cargo.lock", r'(^name = "chatgpt-use"\nversion = ")({version})', 1),
    # The Python package keeps a version of its own and hatchling reads it
    # from here: a release that left it behind would leave the Python
    # `chatgpt-use --version` out of step with the Rust one, and the contract
    # (which names the version the Python CLI must print) with it.
    ("src/chatgpt_use/__init__.py", r'(__version__ = ")({version})', 1),
    # The contract snapshot is generated from the Rust version, and the Rust
    # test gate proves it fresh on every commit, so only the version can be
    # stale here. The recorded MCP example keeps the version it was recorded
    # with and is not one of these three.
    ("docs/contract/contract.json", r'("version": ")({version})', 3),
    ("docs/contract/help.txt", r"(chatgpt-use )({version})", 1),
]
RELEASABLE = re.compile(r"^(feat|fix)(\([^)]*\))?(!)?: ")


def git(*args):
    return subprocess.check_output(("git", *args), text=True)


def main():
    stable = re.compile(re.escape(TAG_PREFIX) + r"(\d+)\.(\d+)\.(\d+)$")
    tags = git("tag", "--list", TAG_PREFIX + "*", "--sort=-version:refname").split()
    latest = next(tag for tag in tags if stable.match(tag))
    log = ["log", "--no-merges", "--format=%s", latest + "..HEAD"]
    if RELEASE_PATHS:
        log += ["--", *RELEASE_PATHS]
    subjects = [RELEASABLE.match(line) for line in git(*log).splitlines()]
    subjects = [match for match in subjects if match]
    if not subjects:
        return
    major, minor, patch = map(int, stable.match(latest).groups())
    if any(match.group(1) == "feat" or match.group(3) for match in subjects):
        minor, patch = minor + 1, 0
    else:
        patch += 1
    current = latest[len(TAG_PREFIX) :]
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
