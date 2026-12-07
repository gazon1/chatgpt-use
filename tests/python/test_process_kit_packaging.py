"""The shared library in THIS repository: the licence it ships with.

The package is its own project, but it is developed inside this repository
until its own repository and its own owner are confirmed (ADR 0007). So the
licence it ships is the repository's licence, with the repository's
copyright holder - and the two may not drift: a package that claims a
different holder than the repository it was cut out of is a licensing
question nobody answered on purpose.

The test lives HERE and not in the package's own suite: the package must
stay standalone, and a check that reaches into the repository it happens to
live in is not a check the package can carry with it.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "packages" / "process-kit"


def _licence() -> str:
    return (ROOT / "LICENSE").read_text(encoding="utf-8")


def _holder(text: str) -> str:
    """The copyright line the licence names."""
    for line in text.splitlines():
        if line.startswith("Copyright"):
            return line
    raise AssertionError("the licence names no copyright holder")


def test_the_package_ships_the_repository_licence() -> None:
    """The package carries the licence of the repository it lives in."""
    assert (PACKAGE / "LICENSE").read_text(encoding="utf-8") == _licence()


def test_the_package_metadata_names_the_same_licence() -> None:
    """The metadata and the licence file say the same thing."""
    config = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))
    project = config["project"]
    assert isinstance(project, dict)
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    assert "MIT License" in _licence()


def test_the_package_readme_names_the_same_copyright_holder() -> None:
    """The README, the metadata and the licence file agree on the holder."""
    readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
    assert _holder(_licence()) in readme
