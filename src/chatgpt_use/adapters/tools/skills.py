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
    """The skills under the root, one `- name: description` line each."""
    root = skills_dir(roots)
    if root is None:
        raise _disabled_message()
    try:
        entries = list(root.iterdir())
    except OSError as exc:
        raise ValueError(f"list_skills: cannot read skills dir {root}: {exc}") from exc

    resolved_root = _resolved(root)
    found: list[tuple[str, str]] = []
    for entry in entries:
        skill_md = entry / "SKILL.md"
        # `is_file()` follows a link; a `SKILL.md` that is one could point
        # anywhere. Only a real file inside the skill root is a skill.
        if not skill_md.is_file() or skill_md.is_symlink():
            continue
        if not _within(resolved_root, skill_md):
            continue
        try:
            head = skill_md.read_text(encoding="utf-8", errors="replace")[:_FRONTMATTER_BYTES]
        except OSError:
            continue
        found.append(parse_skill_frontmatter(head, entry.name))

    if not found:
        return f"(no skills found under {root})"
    found.sort(key=lambda item: item[0])
    lines = [
        f"{len(found)} skills available (call read_skill <name> to learn how to use one):",
        "",
    ]
    lines.extend(f"- {name}: {desc}" for name, desc in found)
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

    content = skill_md.read_text(encoding="utf-8", errors="replace")[:SKILL_MD_MAX_CHARS]
    files = _skill_files(skill_root)
    files_block = "\n".join(f"- {item}" for item in files)
    return (
        f"# skill: {name}\n"
        f"# location: {skill_root}\n\n"
        f"## SKILL.md\n{content}\n\n"
        f"## files in this skill ({len(files)} total)\n{files_block}\n\n"
        "To use this skill, run the relevant commands with the bash tool "
        f"(paths above are relative to {skill_root})."
    )


def _skill_files(skill_root: Path) -> list[str]:
    """The files in one skill, up to the budget, never through a link out."""
    resolved = _resolved(skill_root)
    files: list[str] = []
    if not skill_root.is_dir():
        return files
    for file_path in sorted(skill_root.rglob("*")):
        if len(files) >= SKILL_MAX_FILES:
            break
        # A link inside the skill that leaves it is not a skill file.
        if file_path.is_file() and _within(resolved, file_path):
            files.append(file_path.relative_to(skill_root).as_posix())
    return files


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
