"""The published artifact has to be one PyPI can serve (ADR 0012).

The shared process library is pinned in the development tree by URL and by
hash, and an index refuses an uploaded artifact whose own metadata declares
a direct dependency: the upload fails with a 400 and a message about
`requires_dist`. The published metadata therefore names the distribution the
index serves, and the release rewrites that ONE requirement before the build.

These tests hold both ends of that: the development tree keeps the pinned
artifact, the published metadata carries the distribution, and the release
runs the rewrite and checks the artifact it is about to upload.

The workflow is read as text on purpose: the project has no YAML parser as a
dependency, and adding one for a guard test would be a heavier answer than
the question needs.
"""

from __future__ import annotations

import importlib.util
import re
import tomllib
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = ROOT / "pyproject.toml"
LOCKFILE = ROOT / "uv.lock"
WORKFLOW = ROOT / ".github" / "workflows" / "release-python.yml"

#: The direct reference in the development tree: the artifact, by URL and by
#: hash.
_DIRECT_REFERENCE = re.compile(r'"process-kit @ (?P<url>[^"#]+)#sha256=(?P<hash>[0-9a-f]{64})"')


def _script():
    """The publication script, loaded from the tree (it is not a package module)."""
    spec = importlib.util.spec_from_file_location(
        "prepare_pypi_build", ROOT / "scripts" / "prepare-pypi-build.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wheel(path: Path, requirements: list[str]) -> Path:
    """A wheel whose METADATA declares the given requirements."""
    metadata = "\n".join(f"Requires-Dist: {item}" for item in requirements)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("chatgpt_use-0.0.0.dist-info/METADATA", metadata)
    return path


def test_the_development_tree_pins_the_shared_library_by_hash() -> None:
    """The tree that is tested installs the exact artifact the tests ran on."""
    text = PYPROJECT.read_text(encoding="utf-8")
    match = _DIRECT_REFERENCE.search(text)
    assert match is not None, "the shared library is not pinned by URL and hash any more"
    assert match.group("url").endswith("process_kit-0.3.0-py3-none-any.whl")
    # The lockfile records the hash of the very artifact the pin names, so
    # the environment of the tests cannot drift from the pin.
    lock = LOCKFILE.read_text(encoding="utf-8")
    assert match.group("hash") in lock, "the lockfile does not record the pinned hash"


def test_the_published_metadata_names_the_distribution_the_index_serves() -> None:
    """The rewritten requirement is a plain, exact requirement."""
    script = _script()
    rewritten = script.rewrite(PYPROJECT.read_text(encoding="utf-8"))
    assert script.PUBLISHED_REQUIREMENT in rewritten
    assert " @ " not in rewritten, "a direct reference survived the rewrite"
    requirement = Requirement(script.PUBLISHED_REQUIREMENT)
    assert requirement.name == script.DISTRIBUTION
    # The version is exact: a range would make the behaviour of an
    # installation a function of the day it was installed.
    assert str(requirement.specifier) == f"=={script.VERSION}"


def test_the_rewrite_is_idempotent() -> None:
    """The script may run twice on the same checkout."""
    script = _script()
    once = script.rewrite(PYPROJECT.read_text(encoding="utf-8"))
    assert script.rewrite(once) == once


def test_a_wheel_with_a_direct_reference_is_refused(tmp_path: Path) -> None:
    """The artifact the index would refuse does not pass the release."""
    script = _script()
    wheel = _wheel(
        tmp_path / "chatgpt_use-0.0.0-py3-none-any.whl",
        ["process-kit @ https://example.invalid/x.whl"],
    )
    with pytest.raises(SystemExit) as failure:
        script.check_wheel(wheel)
    assert "direct dependency" in str(failure.value)


def test_a_wheel_that_names_the_distribution_is_accepted(tmp_path: Path) -> None:
    """The artifact the index serves passes the release."""
    script = _script()
    wheel = _wheel(tmp_path / "chatgpt_use-0.0.0-py3-none-any.whl", [script.PUBLISHED_REQUIREMENT])
    script.check_wheel(wheel)
    assert script.requirements_of(wheel) == [script.PUBLISHED_REQUIREMENT]


def test_a_wheel_without_the_shared_library_is_refused(tmp_path: Path) -> None:
    """A wheel that dropped the library would install without it."""
    script = _script()
    wheel = _wheel(tmp_path / "chatgpt_use-0.0.0-py3-none-any.whl", ["psutil>=5.9,<8"])
    with pytest.raises(SystemExit) as failure:
        script.check_wheel(wheel)
    assert script.PUBLISHED_REQUIREMENT in str(failure.value)


def test_the_release_rewrites_the_metadata_and_checks_the_artifact() -> None:
    """The release runs the rewrite before the build and checks the wheel."""
    text = WORKFLOW.read_text(encoding="utf-8")
    rewrite = text.find("scripts/prepare-pypi-build.py\n")
    build = text.find("uv build --out-dir dist")
    check = text.find("--check-wheel")
    assert rewrite != -1, "the release does not rewrite the metadata"
    assert build != -1, "the release does not build the artifacts"
    assert check != -1, "the release does not check the artifact it uploads"
    assert rewrite < build < check, "the rewrite, the build and the check are out of order"


def test_the_published_metadata_is_not_built_from_a_range() -> None:
    """The dependency the index serves is pinned by version, not by range."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    dependencies = project["project"]["dependencies"]
    pinned = [item for item in dependencies if item.startswith("process-kit @")]
    assert len(pinned) == 1, "the shared library is not pinned exactly once"
    assert "#sha256=" in pinned[0]
