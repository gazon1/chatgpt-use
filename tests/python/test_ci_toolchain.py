"""The CI toolchain has to match what the code needs, and it has to say so once.

Two things had drifted apart, and neither drift broke a build on its own:

- `grep` shells out to ripgrep, and ripgrep is a RUNTIME requirement of the
  port. The pytest job installed Python and uv and nothing else, so the
  ripgrep-backed tests were SKIPPED on CI: they could not fail, and nobody
  noticed that they had stopped running.
- the MCP SDK is imported down to its internals (`mcp.server.auth.*`), so a
  major release of it could break the OAuth adapter. The requirement was
  unbounded, which turned the next major into a surprise instead of a
  decision.

So the workflow is checked here: every job that runs pytest has ripgrep, the
ripgrep version is written down ONCE (in mise.toml), and the MCP SDK carries
an upper bound. The versions themselves are NOT repeated here — a test that
carries a version is a second source of truth, which is the thing this file
exists to prevent.

The workflow is read as text on purpose: the project has no YAML parser as a
dependency, and adding one for a guard test would be a heavier answer than
the question needs.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
MISE = ROOT / "mise.toml"
PYPROJECT = ROOT / "pyproject.toml"

#: A job header in the workflow: two spaces, the name, a colon.
_JOB = re.compile(r"^  ([A-Za-z0-9_-]+):\s*$")

#: A version written next to the word "ripgrep": the pin belongs in mise.toml.
_PINNED_RIPGREP = re.compile(r"ripgrep[^\n]*?\d+\.\d+\.\d+")

#: The exact pin mise.toml has to keep, because the workflow reads it with sed.
_MISE_PIN = re.compile(r'^ripgrep = "(\d+\.\d+\.\d+)"$', re.MULTILINE)


def _jobs(text: str) -> dict[str, str]:
    """The jobs of the workflow, each with the steps that belong to it."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.startswith("jobs:"))
    blocks: dict[str, str] = {}
    name: str | None = None
    begin = start
    for index in range(start + 1, len(lines)):
        match = _JOB.match(lines[index])
        if match is None:
            continue
        if name is not None:
            blocks[name] = "\n".join(lines[begin:index])
        name = match.group(1)
        begin = index
    if name is not None:
        blocks[name] = "\n".join(lines[begin:])
    return blocks


def _has_ripgrep(block: str) -> bool:
    """Whether a job ends up with ripgrep: it installs it, or the toolchain does."""
    if "ripgrep" in block:
        return True
    # The mise toolchain installs every tool mise.toml pins, ripgrep among
    # them, and puts them on PATH.
    return "jdx/mise-action" in block and "install: true" in block


def test_every_pytest_job_has_ripgrep() -> None:
    """A test that cannot run is not a test.

    The ripgrep-backed tests are skipped when ripgrep is missing, so a job
    without ripgrep reports green while checking nothing. Every job that
    runs pytest has to have it.
    """
    blocks = _jobs(WORKFLOW.read_text(encoding="utf-8"))
    assert blocks, "the workflow has no jobs"
    for name, block in blocks.items():
        if "pytest" not in block:
            continue
        assert _has_ripgrep(block), f"the {name} job runs pytest without ripgrep"


def test_the_ripgrep_version_is_written_once() -> None:
    """The pin lives in mise.toml, and nowhere else.

    A version in the workflow is a version that drifts: the workflow would
    install a ripgrep the lockfile of the toolchain does not know about.
    """
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert not _PINNED_RIPGREP.search(workflow), "the workflow repeats the ripgrep version"
    mise = MISE.read_text(encoding="utf-8")
    assert _MISE_PIN.search(mise), "mise.toml must keep the exact ripgrep pin"


def test_the_mcp_sdk_has_an_upper_bound() -> None:
    """The SDK's internals are imported, so a major cannot come silently.

    `mcp.server.auth.handlers`, `mcp.server.auth.routes` and
    `mcp.server.auth.provider` are SDK internals: a major release may move
    them, and the OAuth adapter would break on an upgrade the requirement
    allowed.
    """
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    requirements = [Requirement(raw) for raw in data["project"]["dependencies"]]
    mcp = next(requirement for requirement in requirements if requirement.name == "mcp")
    assert any(spec.operator in ("<", "<=") for spec in mcp.specifier), (
        f"the mcp requirement {mcp} has no upper bound"
    )
    assert any(spec.operator in (">=", ">") for spec in mcp.specifier), (
        f"the mcp requirement {mcp} has no lower bound"
    )


def test_ci_checks_the_minimum_mcp_sdk() -> None:
    """The floor of the range is checked, not claimed.

    The upper bound is the locked version, which the suite runs against
    anyway; the lower bound has to be installed and tested on its own.
    """
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "mcp==" in workflow, "CI does not install the minimum MCP SDK"
    assert "test_mcp" in workflow, "CI does not run the MCP tests against the minimum SDK"
