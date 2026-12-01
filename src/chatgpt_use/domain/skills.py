"""The records of the installed copies of the skill (issue #7).

The shape of an installed skill is protocol-neutral data: the use case
reports it, the outside world finds it and refreshes it. Both layers need
it, so it lives in the domain — the layer both of them may depend on.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["SkillInstall"]


@dataclass(frozen=True, slots=True)
class SkillInstall:
    """One installed copy of the skill and the command that refreshes it."""

    channel: str  # claude-plugin | git | copy
    path: str
    update: str
