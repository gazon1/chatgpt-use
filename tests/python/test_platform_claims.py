"""The declared platform support is the platform CI tests (issue #68).

`pyproject.toml` claims a platform and a Python version, and the CI workflows
decide where the claim is checked. A claim no job exercises is a claim that
only fails on a user's machine, and a job on a platform the classifiers
dropped is a support claim in disguise — so the two are compared here, and a
change to one that does not match the other fails the suite.

Linux is the supported platform: the shell tool is POSIX `sh`, and the
process-group handling the tools rely on is Linux's. Python 3.12 is the
supported version, because it is the only one CI runs.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = ROOT / "pyproject.toml"
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

#: The platform the classifiers claim, and the only one CI runs.
SUPPORTED_OS = "Operating System :: POSIX :: Linux"

#: The Python versions the classifiers claim, and the only ones CI runs.
SUPPORTED_PYTHON = {"3.12"}

#: The platforms the classifiers dropped. A workflow that names one is
#: claiming it after all.
DROPPED_OS = ("windows", "macos")


def _project() -> dict[str, Any]:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]


def _classifiers() -> list[str]:
    return list(_project()["classifiers"])


def _matrix_values(text: str, key: str) -> set[str]:
    """The values of a CI matrix key, e.g. `os: [ubuntu-latest]`."""
    found: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith(f"{key}:"):
            continue
        values = stripped.split(":", 1)[1].strip()
        if not (values.startswith("[") and values.endswith("]")):
            continue
        for item in values[1:-1].split(","):
            found.add(item.strip().strip('"').strip("'"))
    return found


def test_the_classifiers_name_one_platform_and_the_tested_python() -> None:
    classifiers = _classifiers()
    operating = [name for name in classifiers if name.startswith("Operating System ::")]
    assert operating == [SUPPORTED_OS]
    python = {
        name.rsplit(" ", 1)[-1]
        for name in classifiers
        if name.startswith("Programming Language :: Python ::")
    }
    assert python == SUPPORTED_PYTHON


def test_requires_python_allows_exactly_the_claimed_versions() -> None:
    """The installable range is the claimed range, not a wider one.

    A `requires-python` that allows a version nobody tested lets a user
    install a package whose support for that version is a guess.
    """
    spec = str(_project()["requires-python"])
    lower = upper = None
    for part in spec.split(","):
        if part.startswith(">="):
            lower = part[2:].strip()
        elif part.startswith("<"):
            upper = part[1:].strip()
    assert lower is not None and upper is not None, f"unreadable range: {spec}"
    major, minor = (int(part) for part in lower.split("."))
    end = tuple(int(part) for part in upper.split("."))
    allowed = set()
    while (major, minor) < end:
        allowed.add(f"{major}.{minor}")
        minor += 1
    assert allowed == SUPPORTED_PYTHON


def test_no_workflow_names_a_platform_the_classifiers_dropped() -> None:
    assert WORKFLOWS, "the workflows are missing"
    for path in WORKFLOWS:
        text = path.read_text(encoding="utf-8").lower()
        for platform in DROPPED_OS:
            assert platform not in text, f"{path.name} names {platform}"


def test_every_workflow_runs_on_the_supported_platform() -> None:
    for path in WORKFLOWS:
        values = _matrix_values(path.read_text(encoding="utf-8"), "os")
        assert values <= {"ubuntu-latest"}, f"{path.name} runs on {values}"


def test_the_test_matrix_is_the_claimed_platform_and_version() -> None:
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert _matrix_values(text, "os") == {"ubuntu-latest"}
    assert _matrix_values(text, "python-version") == SUPPORTED_PYTHON
