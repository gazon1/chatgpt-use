"""`upgrade [--check] [--json]` — install the latest published release through
the route chatgpt-use was installed with, then refresh every installed copy of
the skill.

Issue #7 owns this command: the distribution moved from GitHub Release binaries
to a Python package, so the route is uv (or pipx) and the latest version comes
from the package index.

The use case owns the decisions; the outside world (the index, the filesystem,
the installer) comes in through the ports.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Protocol

from ..domain.errors import RequestStatus
from ..domain.models import CommandOutcome
from .requests import UpgradeRequest

__all__ = ["NAME", "Report", "SkillInstall", "UpgradePorts", "is_newer", "run", "status_line"]

NAME = "chatgpt-use"


@dataclass(frozen=True, slots=True)
class SkillInstall:
    """One installed copy of the skill and the command that refreshes it."""

    channel: str  # claude-plugin | git | copy
    path: str
    update: str


@dataclass(frozen=True, slots=True)
class Report:
    """What `--json` prints."""

    name: str
    current: str
    latest: str | None
    update_available: bool
    skills: tuple[SkillInstall, ...]
    error: str | None = None

    def to_json(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "current": self.current,
            "latest": self.latest,
            "update_available": self.update_available,
            "skills": [
                {"channel": skill.channel, "path": skill.path, "update": skill.update}
                for skill in self.skills
            ],
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload


class UpgradePorts(Protocol):
    """Everything the upgrade use case needs from the outside world."""

    def current_version(self) -> str:
        """The version of the running command."""
        ...

    def latest_version(self) -> str:
        """The newest published version. Raises when the index cannot be read."""
        ...

    def skill_installs(self) -> list[SkillInstall]:
        """Every installed copy of the skill."""
        ...

    def install(self, latest: str) -> tuple[bool, str]:
        """Install `latest` through the route the command was installed with.

        Returns whether it worked and the line to print about it.
        """
        ...

    def refresh(self, skill: SkillInstall) -> tuple[bool, str]:
        """Refresh one installed copy of the skill.

        Returns whether it worked and the line to print about it.
        """
        ...

    def release_notes_url(self, latest: str) -> str:
        """Where the release notes of `latest` live."""
        ...


def parse_version(text: str) -> list[int] | None:
    """`v1.2.3` / `1.2.3` → `[1, 2, 3]`; anything else → None."""
    stripped = text.strip().removeprefix("v")
    parts = stripped.split(".")
    if not 2 <= len(parts) <= 4:
        return None
    try:
        return [int(part) for part in parts]
    except ValueError:
        return None


def is_newer(latest: str, current: str) -> bool:
    """Whether `latest` is a strictly newer version than `current`."""
    left = parse_version(latest)
    right = parse_version(current)
    if left is None or right is None:
        return False
    width = max(len(left), len(right))
    return left + [0] * (width - len(left)) > right + [0] * (width - len(right))


def status_line(current: str, latest: str) -> str:
    """The one line that says where the command stands."""
    if is_newer(latest, current):
        return f"{NAME} {current} -> {latest}"
    return f"{NAME} {current} is up to date"


def run(request: UpgradeRequest, ports: UpgradePorts) -> CommandOutcome:
    """Report the version, install the latest one and refresh the skills."""
    current = ports.current_version()
    latest: str | None
    error: str | None = None
    try:
        latest = ports.latest_version()
    except Exception as exc:  # the index is the outside world; it can be down
        latest = None
        error = str(exc)
    skills = tuple(ports.skill_installs())
    available = latest is not None and is_newer(latest, current)
    report = Report(NAME, current, latest, available, skills, error)

    if request.json_output:
        ok = latest is not None
        return CommandOutcome(
            status=RequestStatus.completed if ok else RequestStatus.failed,
            text=json.dumps(report.to_json(), indent=2),
        )

    if latest is None:
        return CommandOutcome(
            status=RequestStatus.failed,
            text=f"error: could not read the latest release: {error}",
        )

    lines = [status_line(current, latest)]
    if request.check:
        lines += [
            f"skill [{skill.channel}] {skill.path} (refresh: {skill.update})" for skill in skills
        ]
        return CommandOutcome(status=RequestStatus.completed, text="\n".join(lines))

    failed = False
    if available:
        installed, message = ports.install(latest)
        lines.append(message)
        if installed:
            lines.append(f"upgraded {NAME} {current} -> {latest}")
            lines.append(f"release notes: {ports.release_notes_url(latest)}")
        else:
            failed = True
    for skill in skills:
        refreshed, message = ports.refresh(skill)
        lines.append(message)
        failed = failed or not refreshed
    return CommandOutcome(
        status=RequestStatus.failed if failed else RequestStatus.completed,
        text="\n".join(lines),
    )
