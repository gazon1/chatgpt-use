"""The tools adapter: the local tools the agent may call.

The layer is split by tool family and by policy, so each part is testable on
its own: the catalog and the schemas, the filesystem tools, the shell tool,
the git tools, the skills tools, and the permission/approval policy. The
parts land with the tool port (issue #17); the import direction they obey is
already fixed — this package may import the domain and nothing else.
"""

from __future__ import annotations

__all__: list[str] = []
