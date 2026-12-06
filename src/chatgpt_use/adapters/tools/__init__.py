"""Local tools: catalog, policy, and execution.

The tool specs/catalog, implementations, and permission/approval policy are
separate responsibilities inside this boundary. `executor.py` is the facade
that dispatches; the work lives in `filesystem`, `search`, `shell`, `skills`
and `worktree`, and git runs in the sibling facade `adapters/git`. Only the
catalog, the executor and the skill roots are exported here.
"""

from .catalog import (
    READ_ONLY_PROFILE_TOOLS,
    RESULT_MAX_CHARS,
    TOOL_CATALOG,
    catalog_for_profile,
    is_read_only,
    tool_specs,
)
from .executor import ToolExecutor
from .policy import gate_command
from .skills import SkillRoots

__all__ = [
    "READ_ONLY_PROFILE_TOOLS",
    "RESULT_MAX_CHARS",
    "TOOL_CATALOG",
    "SkillRoots",
    "ToolExecutor",
    "catalog_for_profile",
    "gate_command",
    "is_read_only",
    "tool_specs",
]
