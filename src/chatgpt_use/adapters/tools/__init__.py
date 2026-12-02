"""Local tools: catalog, policy, and execution.

The tool specs/catalog, implementations, and permission/approval policy are
separate responsibilities inside this boundary. Only the catalog and executor
entry points are exported here.
"""

from .catalog import (
    READ_ONLY_PROFILE_TOOLS,
    RESULT_MAX_CHARS,
    TOOL_CATALOG,
    catalog_for_profile,
    is_read_only,
    tool_specs,
)
from .executor import SkillRoots, ToolExecutor
from .policy import gate_command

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
