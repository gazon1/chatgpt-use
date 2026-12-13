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
import shutil
import subprocess
import sys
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


def test_the_pin_names_the_distribution_of_the_artifact_it_points_at() -> None:
    """The requirement and the wheel have to be the same distribution.

    A direct reference names a distribution AND an artifact, and the file
    name of the wheel says which distribution and which version that
    artifact is. A pin that names one and points at the other installs
    something else, and the hash would not save it.
    """
    script = _script()
    script.check_pin(PYPROJECT.read_text(encoding="utf-8"))
    match = _DIRECT_REFERENCE.search(PYPROJECT.read_text(encoding="utf-8"))
    assert match is not None
    filename = match.group("url").rsplit("/", 1)[-1]
    assert filename.startswith("process_kit-"), filename
    assert script.normalize("process-kit") == script.normalize("process_kit")


def test_a_pin_that_names_another_distribution_is_refused() -> None:
    """A pin that points at the wheel of another distribution is refused."""
    script = _script()
    text = PYPROJECT.read_text(encoding="utf-8").replace('"process-kit @ ', '"stranger-kit @ ', 1)
    with pytest.raises(SystemExit) as failure:
        script.check_pin(text)
    assert "names stranger-kit" in str(failure.value), str(failure.value)


def _pinned_line(text: str) -> str:
    """The line of the tree that pins the shared library."""
    for line in text.splitlines():
        if "process-kit @" in line:
            return line
    raise AssertionError("the tree does not pin the shared library")


def test_a_pin_that_is_declared_twice_is_refused() -> None:
    """One pin, declared once: two of them are two different artifacts."""
    script = _script()
    text = PYPROJECT.read_text(encoding="utf-8")
    line = _pinned_line(text)
    doubled = text.replace(line, f"{line}\n{line}", 1)
    with pytest.raises(SystemExit) as failure:
        script.check_pin(doubled)
    assert "exactly one" in str(failure.value), str(failure.value)


def test_a_pin_that_points_at_another_version_is_refused() -> None:
    """The pin and the published requirement are the same version."""
    script = _script()
    text = PYPROJECT.read_text(encoding="utf-8").replace(
        "process_kit-0.3.0-py3-none-any.whl", "process_kit-0.2.0-py3-none-any.whl", 1
    )
    with pytest.raises(SystemExit) as failure:
        script.check_pin(text)
    assert "versions have to be the same" in str(failure.value), str(failure.value)


def test_a_pin_without_its_hash_is_refused() -> None:
    """A pin by URL alone is not a pin: the artifact could change."""
    script = _script()
    text = PYPROJECT.read_text(encoding="utf-8")
    line = _pinned_line(text)
    unhashed = line.split("#sha256=")[0] + '",'
    with pytest.raises(SystemExit) as failure:
        script.check_pin(text.replace(line, unhashed, 1))
    assert "pinned by its hash" in str(failure.value), str(failure.value)


def test_a_tree_without_the_shared_library_is_refused() -> None:
    """The dependency that moved has to be followed, not dropped."""
    script = _script()
    text = PYPROJECT.read_text(encoding="utf-8")
    line = _pinned_line(text)
    with pytest.raises(SystemExit) as failure:
        script.rewrite(text.replace(line, "", 1))
    assert "no requirement on the shared library" in str(failure.value), str(failure.value)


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


def test_a_wheel_that_declares_the_library_twice_is_refused(tmp_path: Path) -> None:
    """One dependency, declared once: a duplicate is a different install."""
    script = _script()
    wheel = _wheel(
        tmp_path / "chatgpt_use-0.0.0-py3-none-any.whl",
        [script.PUBLISHED_REQUIREMENT, script.PUBLISHED_REQUIREMENT],
    )
    with pytest.raises(SystemExit) as failure:
        script.check_wheel(wheel)
    assert "2 times" in str(failure.value), str(failure.value)


def test_a_wheel_that_names_the_library_by_its_pinned_name_is_refused(
    tmp_path: Path,
) -> None:
    """The published metadata names the distribution the index serves."""
    script = _script()
    wheel = _wheel(
        tmp_path / "chatgpt_use-0.0.0-py3-none-any.whl",
        [f"{script.PINNED_NAME}=={script.VERSION}"],
    )
    with pytest.raises(SystemExit) as failure:
        script.check_wheel(wheel)
    assert script.PUBLISHED_REQUIREMENT in str(failure.value), str(failure.value)


def test_a_wheel_that_pins_another_version_is_refused(tmp_path: Path) -> None:
    """The published metadata pins one version, and it is this one."""
    script = _script()
    wheel = _wheel(
        tmp_path / "chatgpt_use-0.0.0-py3-none-any.whl",
        [f"{script.DISTRIBUTION}==0.2.0"],
    )
    with pytest.raises(SystemExit) as failure:
        script.check_wheel(wheel)
    assert script.PUBLISHED_REQUIREMENT in str(failure.value), str(failure.value)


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


def test_the_release_checks_the_dependency_before_it_publishes() -> None:
    """The dependency is checked BEFORE the upload, not after it.

    The `verify` job runs after the upload, so it cannot keep an
    uninstallable artifact off the index: it can only report a release that
    already happened. The check that keeps the index clean has to be in the
    publish job, and it has to run before `uv publish` - and it has to be
    the dependency itself, installed and imported, not a name in a file.
    """
    text = WORKFLOW.read_text(encoding="utf-8")
    dependency = text.find("gazon-process-kit==0.3.0")
    publish = text.find("uv publish")
    assert dependency != -1, "the release does not check the dependency it publishes with"
    assert publish != -1, "the release does not publish"
    assert dependency < publish, "the dependency is checked after the upload"
    assert "import process_kit" in text, "the dependency is not proved to be usable"


def test_the_published_metadata_is_not_built_from_a_range() -> None:
    """The dependency the index serves is pinned by version, not by range."""
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    dependencies = project["project"]["dependencies"]
    pinned = [item for item in dependencies if item.startswith("process-kit @")]
    assert len(pinned) == 1, "the shared library is not pinned exactly once"
    assert "#sha256=" in pinned[0]


def test_the_rewrite_does_not_touch_the_developers_checkout(tmp_path: Path) -> None:
    """The rewrite happens in the disposable checkout of the release.

    The tree that is developed and tested keeps the pinned artifact: the
    tests run against exactly the wheel the pin names, and a rewrite here
    would break that.
    """
    before = PYPROJECT.read_text(encoding="utf-8")
    copy = tmp_path / "pyproject.toml"
    copy.write_text(before, encoding="utf-8")
    finished = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "prepare-pypi-build.py"), str(copy)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    assert PYPROJECT.read_text(encoding="utf-8") == before, "the checkout was rewritten"
    rewritten = copy.read_text(encoding="utf-8")
    assert _script().PUBLISHED_REQUIREMENT in rewritten
    assert " @ " not in rewritten, "a direct reference survived the rewrite"


def test_the_release_build_carries_the_published_requirement(tmp_path: Path) -> None:
    """The REAL build, in a disposable checkout, carries the requirement.

    The rewrite and the build are what the release does, so the artifact
    they produce is what the index is asked to serve. A wheel that carried
    anything else would be refused by the index - or, worse, served. The
    wheel is therefore built here, from a checkout that is thrown away
    afterwards, and the developer's own checkout is left exactly as it
    was.
    """
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed; the pinned toolchain installs it")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shutil.copytree(ROOT / "src", checkout / "src")
    for name in ("pyproject.toml", "README.md", "LICENSE", "SKILL.md"):
        shutil.copy2(ROOT / name, checkout / name)
    before = PYPROJECT.read_text(encoding="utf-8")

    rewritten = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "prepare-pypi-build.py"),
            str(checkout / "pyproject.toml"),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert rewritten.returncode == 0, rewritten.stderr

    built = subprocess.run(
        [uv, "build", "--wheel", "--out-dir", str(checkout / "dist"), str(checkout)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    wheels = list((checkout / "dist").glob("*.whl"))
    assert len(wheels) == 1, f"the build produced {len(wheels)} wheels"

    script = _script()
    # The release's own check, on the artifact the release would upload.
    script.check_wheel(wheels[0])
    requirements = script.requirements_of(wheels[0])
    shared = [
        item
        for item in requirements
        if script.requirement_name(item)
        in {script.normalize(script.DISTRIBUTION), script.normalize(script.PINNED_NAME)}
    ]
    assert shared == [script.PUBLISHED_REQUIREMENT], shared
    assert not [item for item in requirements if " @ " in item], requirements

    # And the developer's checkout is untouched by the release's rewrite.
    assert PYPROJECT.read_text(encoding="utf-8") == before, "the checkout was rewritten"
