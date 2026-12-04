"""Skill discovery and reading: `list_skills` and `read_skill`.

A skill is a directory under the skill root holding a `SKILL.md`. The root is
`skill_roots.path`, or the conventional `~/.claude/skills`, or discovery is
disabled (`--skills-dir ""`).

This is a read boundary, and both tools treat it as one. The skill root is
deliberately outside the workspace — it is a shared, user-level directory — so
the checks here are what stop it from becoming an unrestricted filesystem
reader:

- a `SKILL.md` that is itself a symlink is refused, not read through;
- a skill directory that resolves outside the root is refused;
- a file inside a skill that links out of it is not listed;
- the `SKILL.md` payload and the file listing both have a size budget.

Names cannot contain `/`, `\\` or `..`, so a name cannot walk out of the root
before any of the above runs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import filesystem
from .traversal import Traversal

__all__ = [
    "SKILL_MAX_FILES",
    "SKILL_MD_MAX_CHARS",
    "SkillRoots",
    "list_skills",
    "parse_skill_frontmatter",
    "read_skill",
    "skills_dir",
]

#: How much of one `SKILL.md` is returned; instructions are prose, not a payload.
SKILL_MD_MAX_CHARS = 100_000
#: How many files one skill listing names.
SKILL_MAX_FILES = 500
#: How many entries the walk may visit before it stops. Bounds the COST of
#: listing, not only the number of names in the answer.
SKILL_MAX_VISITED = 20_000
#: How much of a `SKILL.md` is read to find the front matter.
_FRONTMATTER_BYTES = 4096

#: The conventional root, used when `SkillRoots.path` is `None`.
DEFAULT_SKILLS_DIR = (".claude", "skills")


@dataclass(frozen=True, slots=True)
class SkillRoots:
    """Where skill discovery looks.

    `disabled` means `list_skills`/`read_skill` report discovery disabled.
    `path=None` means the conventional `~/.claude/skills` root.
    """

    path: Path | None = None
    disabled: bool = False


def skills_dir(roots: SkillRoots) -> Path | None:
    """The root to search, or `None` when discovery is disabled."""
    if roots.disabled:
        return None
    if roots.path is not None:
        return roots.path
    home = Path(os.environ.get("HOME") or str(Path.home()))
    return home.joinpath(*DEFAULT_SKILLS_DIR)


class DiscoveryDisabled(ValueError):
    """Raised when a skill tool is called on a server that disabled discovery."""


def _disabled_message() -> DiscoveryDisabled:
    return DiscoveryDisabled('skill discovery is disabled on this server (--skills-dir "").')


def list_skills(roots: SkillRoots) -> str:
    """The skills under the root, one `- name: description` line each.

    The listing says so when it is not the whole answer. A root with more
    directories than the budget is a root that was not listed completely, and
    handing that back as a plain list reads as "these are all the skills" — the
    model then never learns about the ones it cannot see.
    """
    root = skills_dir(roots)
    if root is None:
        raise _disabled_message()
    entries: list[Path] = []
    state = Traversal.complete()
    visited = 0
    try:
        # `scandir` streams AND the budget is applied inside the loop: slicing
        # a materialised list bounded the ANSWER while the list itself had
        # already cost every entry in the directory.
        #
        # TWO budgets, because one did not bound the walk at all (review
        # P2.2): a root holding a million ordinary FILES and no directories
        # costs every one of them to scan, since `SKILL_MAX_FILES` counts what
        # was FOUND. `SKILL_MAX_VISITED` counts what was LOOKED AT, which is
        # the cost.
        with os.scandir(root) as scanned:
            for entry in scanned:
                visited += 1
                if visited >= SKILL_MAX_VISITED:
                    state = Traversal.partial(
                        f"the listing stopped after visiting {SKILL_MAX_VISITED} entries"
                    )
                    break
                if not entry.is_dir():
                    continue
                if len(entries) >= SKILL_MAX_FILES:
                    state = Traversal.partial(
                        f"the listing stopped at {SKILL_MAX_FILES} directories"
                    )
                    break
                entries.append(Path(entry.path))
    except OSError as exc:
        raise ValueError(f"list_skills: cannot read skills dir {root}: {exc}") from exc

    found: list[tuple[str, str]] = []
    for entry in entries:
        skill_md = entry / "SKILL.md"
        # READ THROUGH A VERIFIED DESCRIPTOR, not by re-opening the path (review
        # R20): `is_file`, `is_symlink` and `_within` described what the path
        # meant a moment ago, and `skill_md.open()` resolved it again — so a
        # directory or file swapped for an external symlink in between put the
        # first bytes of an arbitrary file into a skill DESCRIPTION. The checks
        # above are gone with it: `open_file_beneath` refuses a symlinked
        # component AND a symlinked file, so there is nothing left to check
        # separately.
        #
        # The READ is inside the same `try` as the open (review R21): it used
        # to be outside, so an I/O error on one file aborted the whole listing
        # instead of skipping that skill — one unreadable file hid every other
        # skill. `fdopen` owns the descriptor, so the `with` still closes it on
        # the error path.
        try:
            handle = filesystem.open_file_beneath(skill_md, os.O_RDONLY)
            with os.fdopen(handle, "rb") as opened:
                head = opened.read(_FRONTMATTER_BYTES).decode("utf-8", errors="replace")
        except (OSError, ValueError) as exc:
            # SKIPPED, and the listing must SAY so (review R22). The same rule
            # the budget already follows: a walk that omitted something cannot
            # be reported as the complete set, or a consumer reads an
            # incomplete inventory as the whole of what is available.
            state = state.merge(
                Traversal.partial(
                    f"{entry.name} was not read: {getattr(exc, 'strerror', None) or exc}"
                )
            )
            continue
        found.append(parse_skill_frontmatter(head, entry.name))

    if not found:
        # An empty answer is only honest when the walk FINISHED. If the budget
        # stopped it, "no skills found" claims something the walk cannot know
        # — that there are none — so the partial note is the whole answer.
        body = f"(no skills found under {root})"
        return body + state.note("list_skills")
    found.sort(key=lambda item: item[0])
    lines = [
        f"{len(found)} skills available (call read_skill <name> to learn how to use one):",
        "",
    ]
    lines.extend(f"- {name}: {desc}" for name, desc in found)
    listing_note = state.note("list_skills")
    if listing_note:
        lines.append(listing_note)
    return "\n".join(lines)


def read_skill(roots: SkillRoots, name: str) -> str:
    """One skill's instructions and its file listing."""
    root = skills_dir(roots)
    if root is None:
        raise _disabled_message()
    if "/" in name or "\\" in name or ".." in name:
        raise ValueError(f"read_skill: invalid skill name {name!r}")

    skill_root = root / name
    skill_md = skill_root / "SKILL.md"
    if not skill_md.is_file():
        raise ValueError(
            f"read_skill: no skill named {name!r} (no {skill_md}). "
            "Use list_skills to see what's available."
        )
    # A skill directory that is a symlink could point anywhere; a read boundary
    # that lets it would make the skill root an unrestricted reader. Checked
    # after existence, so a missing skill still says so.
    resolved_root = _resolved(root)
    if not _within(resolved_root, skill_root):
        raise ValueError(f"read_skill: {name!r} resolves outside the skills directory")
    # And the file we are about to read, not only its directory: a `SKILL.md`
    # that is itself a link would slip past the check above.
    resolved_skill = _resolved(skill_root)
    if skill_md.is_symlink() or not _within(resolved_skill, skill_md):
        raise ValueError(f"read_skill: {name!r} has a SKILL.md that leaves the skill root")

    # Read through a DESCRIPTOR, not by re-opening the path (review R20): the
    # checks above describe what the path meant a moment ago, and
    # `skill_md.open()` resolved the whole path again — so a directory or
    # `SKILL.md` swapped for a symlink between the two reads a file outside the
    # skills root. Opening the parent component-by-component with `O_NOFOLLOW`
    # and the final name with `O_NOFOLLOW` makes the checked object the read
    # object.
    try:
        handle = filesystem.open_file_beneath(skill_md, os.O_RDONLY)
    except (OSError, ValueError) as exc:
        raise ValueError(f"read_skill: cannot read {skill_md}: {exc}") from exc
    with os.fdopen(handle, "rb") as opened:
        # Read at most the budget: a SKILL.md is prose instructions, and one
        # that is 200 MB is not a skill anybody wrote. The budget is MARGIN over
        # the limit so "read exactly the limit" and "the file is longer" are
        # distinguishable: reading N bytes cannot tell those apart, and
        # reporting a whole file as a prefix is a lie.
        raw = opened.read(SKILL_MD_MAX_CHARS + 1)
    instructions_cut = len(raw) > SKILL_MD_MAX_CHARS
    content = raw[:SKILL_MD_MAX_CHARS].decode("utf-8", errors="replace")
    files, files_state = _skill_files(skill_root)
    files_block = "\n".join(f"- {item}" for item in files)
    notes: list[str] = []
    if instructions_cut:
        # The unified footer shape (review R28): every producer writes
        # `[<kind>: PARTIAL — …]`, so `_cap` recognises this one too and the
        # warning survives a result that has to be cut.
        notes.append(
            f"[read_skill: PARTIAL — SKILL.md is longer than {SKILL_MD_MAX_CHARS} "
            "characters; these are its first ones.]"
        )
    listing_note = files_state.note("read_skill")
    if listing_note:
        notes.append(listing_note.strip())
    tail = ("\n\n" + "\n".join(notes)) if notes else ""
    return (
        f"# skill: {name}\n"
        f"# location: {skill_root}\n\n"
        f"## SKILL.md\n{content}{tail}\n\n"
        f"## files in this skill ({len(files)}"
        f"{'+ shown' if files_state.stopped else ' total'})\n{files_block}\n\n"
        "To use this skill, run the relevant commands with the bash tool "
        f"(paths above are relative to {skill_root})."
    )


def _skill_files(skill_root: Path) -> tuple[list[str], Traversal]:
    """The files in one skill, and how much of the tree was actually read.

    The state is the point: the caller used to get a plain list that looked
    complete whether the walk had finished, hit `SKILL_MAX_FILES`, or failed to
    read a directory. An unreadable directory is NOT a budget — the skill may
    hold anything behind it, so the listing cannot be called complete.
    """
    resolved = _resolved(skill_root)
    files: list[str] = []
    state = Traversal.complete()
    if not skill_root.is_dir():
        return files, state
    # A streamed walk with a VISIT budget, not `sorted(rglob())`: the sort
    # materialised the whole tree, so `SKILL_MAX_FILES` bounded the answer and
    # not the cost. Symlinks are never followed.
    visited = 0
    stack = [skill_root]
    while stack and len(files) < SKILL_MAX_FILES and visited < SKILL_MAX_VISITED:
        directory = stack.pop()
        try:
            with os.scandir(directory) as scanned:
                for entry in scanned:
                    visited += 1
                    if visited >= SKILL_MAX_VISITED or len(files) >= SKILL_MAX_FILES:
                        state = state.merge(
                            Traversal.partial(
                                f"the walk stopped at {SKILL_MAX_FILES} files / "
                                f"{SKILL_MAX_VISITED} entries"
                            )
                        )
                        break
                    path = Path(entry.path)
                    if entry.is_symlink():
                        # A link that stays inside the skill is a file of the
                        # skill; one that leaves it is not. Neither is entered.
                        if _within(resolved, path):
                            files.append(path.relative_to(skill_root).as_posix())
                        continue
                    if entry.is_dir():
                        stack.append(path)
                    elif _within(resolved, path):
                        files.append(path.relative_to(skill_root).as_posix())
        except OSError as exc:
            # Not a budget: the skill may hold anything behind this directory.
            state = state.merge(
                Traversal.failed(f"cannot read {directory.name!r}: {exc.strerror or exc}")
            )
    if stack and not state.stopped:
        # Entries were left to visit when the loop ended.
        state = Traversal.partial("the walk ended with directories still unvisited")
    return sorted(files), state


def parse_skill_frontmatter(text: str, fallback_name: str) -> tuple[str, str]:
    """The `name` and `description` of a `SKILL.md`'s front matter."""
    name = fallback_name
    desc = ""
    stripped = text.lstrip()
    if stripped.startswith("---"):
        rest = stripped[3:]
        end = rest.find("\n---")
        if end != -1:
            for line in rest[:end].splitlines():
                if line.startswith("name:"):
                    name = line.split(":", 1)[1].strip().strip('"').strip("'")
                elif line.startswith("description:"):
                    desc = line.split(":", 1)[1].strip().strip('"').strip("'")
    return name, desc


def _resolved(path: Path) -> Path:
    """`path` with links followed, or the path itself when it cannot resolve."""
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError):
        return path


def _within(root: Path, candidate: Path) -> bool:
    """Does `candidate` resolve to somewhere under `root`?

    A broken link, a link out of the tree and an unreadable path all answer no:
    the safe direction for a read boundary.
    """
    try:
        return candidate.resolve(strict=True).is_relative_to(root)
    except (OSError, RuntimeError):
        return False
