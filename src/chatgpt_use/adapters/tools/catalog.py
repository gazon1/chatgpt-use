"""The frozen local tool catalog.

`docs/contract/contract.json` → `tools` is the arbiter: names, descriptions,
input schemas, read-only flags, profiles, and the result shape. This module
is data, not behaviour.
"""

from __future__ import annotations

from typing import Any

from ...domain.packets import ToolSpec

__all__ = [
    "FULL_PROFILE_TOOLS",
    "READ_ONLY_PROFILE_TOOLS",
    "READ_ONLY_TOOLS",
    "RESULT_MAX_CHARS",
    "TOOL_CATALOG",
    "TRUNCATION_NOTE",
    "catalog_for_profile",
    "is_read_only",
    "tool_spec",
    "tool_specs",
]

RESULT_MAX_CHARS = 20_000
TRUNCATION_NOTE = (
    "\u2026[output truncated: {total} characters, showing the first {limit} and the "
    "last {tail}. Narrow it: grep -n a pattern, head / tail, sed -n 'a,bp', or "
    "read_file with offset/limit.]"
)

#: The ceiling on a string argument, in characters, per (tool, property).
#:
#: A call arrives as a JSON message body, so an argument has to be bounded
#: before it is read, not after: the schema is the only place that runs ahead
#: of the tool. These are the contract's `maxLength` values, and the tools
#: enforce the same ones — a tool cannot accept what its schema refuses, or
#: the other way round.
PATH_MAX_CHARS = 4_096
#: `write_file`'s content, in CHARACTERS — the schema's `maxLength`.
#:
#: There are THREE ceilings here and they are three different things: the
#: schema counts the characters of the argument, the executor counts the UTF-8
#: bytes it writes, and the transport counts the bytes of the whole request.
#: The schema's is the smallest, and it is sized so that a schema-valid call
#: also fits the transport: a character is 4 bytes in UTF-8 at worst, and 6 in
#: a JSON body (a non-ASCII character escapes to \uXXXX), so 150 000
#: characters is 900 000 bytes of body — inside the 1 MB the HTTP transport
#: accepts. A schema-valid call is therefore never refused by the transport.
WRITE_MAX_CHARS = 150_000
#: The same content in UTF-8 BYTES — the size of the file that lands on disk.
#:
#: Exactly the worst case of the character ceiling (4 bytes per character), so
#: a call the schema accepts is never refused here for being multibyte. That
#: inconsistency — a schema check in characters and an executor check in bytes
#: with different numbers — was the defect.
WRITE_MAX_BYTES = 4 * WRITE_MAX_CHARS
EDIT_MAX_PATTERN_CHARS = 200_000
PATTERN_MAX_CHARS = 100_000
COMMAND_MAX_CHARS = 100_000
REV_MAX_CHARS = 1_024
SKILL_NAME_MAX_CHARS = 200

#: (tool, property) → the ceiling the catalog advertises and the tool applies.
ARG_LIMITS: dict[tuple[str, str], int] = {
    ("read_file", "path"): PATH_MAX_CHARS,
    ("write_file", "path"): PATH_MAX_CHARS,
    # `write_file` takes the CONTENT as a string argument, so the character
    # ceiling is also the argument ceiling.
    ("write_file", "content"): WRITE_MAX_CHARS,
    ("list_dir", "path"): PATH_MAX_CHARS,
    ("grep", "pattern"): PATTERN_MAX_CHARS,
    ("grep", "path"): PATH_MAX_CHARS,
    ("bash", "command"): COMMAND_MAX_CHARS,
    ("edit_file", "path"): PATH_MAX_CHARS,
    ("edit_file", "old_string"): EDIT_MAX_PATTERN_CHARS,
    ("edit_file", "new_string"): EDIT_MAX_PATTERN_CHARS,
    ("git_diff", "path"): PATH_MAX_CHARS,
    ("git_diff", "rev"): REV_MAX_CHARS,
    ("git_show", "rev"): REV_MAX_CHARS,
    ("git_blame", "path"): PATH_MAX_CHARS,
    ("read_skill", "name"): SKILL_NAME_MAX_CHARS,
}


def _spec(
    name: str, description: str, properties: dict[str, Any], required: list[str], read_only: bool
) -> ToolSpec:
    # The size ceilings are stamped here rather than written into every
    # property: `ARG_LIMITS` is the one table, and the executor reads the same
    # one, so the advertised schema and the enforced limit cannot drift.
    for prop, schema in properties.items():
        limit = ARG_LIMITS.get((name, prop))
        if limit is not None:
            schema = {**schema, "maxLength": limit}
            properties[prop] = schema
    return ToolSpec(
        name=name,
        description=description,
        input_schema={"type": "object", "properties": properties, "required": required},
        read_only=read_only,
    )


TOOL_CATALOG: tuple[ToolSpec, ...] = (
    _spec(
        "read_file",
        "Read a file. Small files come back whole; a large one comes back in a window of lines, ending with a note of which lines were shown and the offset to read next. Use grep -n to find the lines you need, then read around them.",
        {
            "path": {
                "type": "string",
                "description": "Path to the file (relative to the working directory or absolute).",
            },
            "offset": {
                "type": "integer",
                "description": "First line to read, 1-based (default 1).",
            },
            "limit": {
                "type": "integer",
                "description": "How many lines to read (default 600, at most 2000).",
            },
        },
        ["path"],
        True,
    ),
    _spec(
        "write_file",
        "Write (create or overwrite) a file with the given content. Requires approval when auto-approve is off.",
        {
            "path": {
                "type": "string",
                "description": "Path to the file to write (relative or absolute).",
            },
            "content": {
                "type": "string",
                "description": "The content to write into the file.",
            },
        },
        ["path", "content"],
        False,
    ),
    _spec(
        "list_dir",
        "List files and directories under a path, recursively. Returns one entry per line.",
        {
            "path": {
                "type": "string",
                "description": "Directory path to list (relative or absolute). Defaults to the working directory if omitted.",
            }
        },
        [],
        True,
    ),
    _spec(
        "grep",
        "Search files for lines matching a regular expression. Returns matching lines with file:line prefixes.",
        {
            "pattern": {
                "type": "string",
                "description": "A regular expression to search for.",
            },
            "path": {
                "type": "string",
                "description": "File or directory path to search (relative or absolute). Defaults to the working directory if omitted.",
            },
        },
        ["pattern"],
        True,
    ),
    _spec(
        "bash",
        "Run a shell command on this machine, like a terminal. Returns stdout + stderr + exit code. When the server runs as a persistent shell session, the working directory and exported environment carry over between calls (so `cd somedir` then `ls` works, and `export X=1` persists). Use it for builds, tests, git, file ops \u2014 anything a real terminal can do.",
        {
            "command": {
                "type": "string",
                "description": "The shell command to execute.",
            }
        },
        ["command"],
        False,
    ),
    _spec(
        "edit_file",
        "Replace one exact occurrence of old_string with new_string in a file (the old_string must be unique). Side-effecting; full profile only.",
        {
            "path": {"type": "string", "description": "File to edit (workspace-relative)."},
            "old_string": {
                "type": "string",
                "description": "Exact text to replace (must occur exactly once).",
            },
            "new_string": {"type": "string", "description": "Replacement text."},
        },
        ["path", "old_string", "new_string"],
        False,
    ),
    _spec(
        "git_status",
        "Show `git status` (short, with branch) for the workspace.",
        {},
        [],
        True,
    ),
    _spec(
        "git_diff",
        "Show `git diff`: the unstaged changes, or with `rev` everything from that commit to the working tree; `stat` for the per-file summary; `path` to limit it to one file.",
        {
            "path": {
                "type": "string",
                "description": "Optional path to diff (workspace-relative).",
            },
            "rev": {
                "type": "string",
                "description": "Optional commit to diff the working tree against.",
            },
            "stat": {"type": "boolean", "description": "Only the per-file summary (--stat)."},
        },
        [],
        True,
    ),
    _spec(
        "git_log",
        "Show the last 30 commits (`git log --oneline`).",
        {},
        [],
        True,
    ),
    _spec(
        "git_show",
        "Show a commit/ref with `git show --stat` (default HEAD).",
        {
            "rev": {"type": "string", "description": "Git revision/ref (default HEAD)."},
        },
        [],
        True,
    ),
    _spec(
        "git_blame",
        "Show `git blame` for a file (workspace-relative).",
        {
            "path": {"type": "string", "description": "File to blame (workspace-relative)."},
        },
        ["path"],
        True,
    ),
    _spec(
        "list_skills",
        "List the local agent SKILLS available on this machine (name + one-line description each). A skill is a reusable capability \u2014 usually a CLI plus instructions (e.g. browser automation, email, image generation, Feishu/Lark ops). To USE one: call read_skill to learn how, then run its commands with the bash tool.",
        {},
        [],
        True,
    ),
    _spec(
        "read_skill",
        "Read a skill's full instructions (its SKILL.md) plus a listing of the files in the skill directory, so you can follow it and run the right commands via the bash tool. Use the skill name from list_skills.",
        {
            "name": {"type": "string", "description": "Skill name (as shown by list_skills)."},
        },
        ["name"],
        True,
    ),
)

READ_ONLY_TOOLS = frozenset(spec.name for spec in TOOL_CATALOG if spec.read_only)
FULL_PROFILE_TOOLS = tuple(spec.name for spec in TOOL_CATALOG)
READ_ONLY_PROFILE_TOOLS = tuple(spec.name for spec in TOOL_CATALOG if spec.read_only)


def tool_specs() -> list[ToolSpec]:
    return [spec.model_copy(deep=True) for spec in TOOL_CATALOG]


def tool_spec(name: str) -> ToolSpec | None:
    for spec in TOOL_CATALOG:
        if spec.name == name:
            return spec.model_copy(deep=True)
    return None


def is_read_only(name: str) -> bool:
    return name in READ_ONLY_TOOLS


def catalog_for_profile(profile: str) -> list[ToolSpec]:
    if profile == "read-only":
        return [spec.model_copy(deep=True) for spec in TOOL_CATALOG if spec.read_only]
    if profile == "full":
        return tool_specs()
    raise ValueError(f"unknown tool profile: {profile!r}")
