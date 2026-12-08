"""The package's own promises about itself.

The package is a separate project that two other projects will depend on,
so the things it claims about itself are checked here rather than assumed:
it pulls in nothing, it imports nothing of a consumer, and it publishes one
small API.
"""

from __future__ import annotations

import ast
import sys
import tomllib
from pathlib import Path

import process_kit

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "process_kit"


def _config() -> dict[str, object]:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _imported_names(path: Path) -> set[str]:
    """Every module the file imports, absolute or relative, as a dotted name."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    package = path.parent.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package if node.level == 1 else f"{package}.{node.module or ''}"
                names.add(base.rstrip("."))
            elif node.module:
                names.add(node.module)
    return names


def test_the_package_depends_on_trio_and_on_nothing_else() -> None:
    """Trio is the runtime, and it is a RUNTIME dependency.

    The package is an async supervisor, so the runtime it needs is not a
    dev dependency: a consumer that installs the wheel gets Trio with it.
    """
    project = _config()["project"]
    assert isinstance(project, dict)
    dependencies = project["dependencies"]
    assert isinstance(dependencies, list)
    assert [name.split(">=")[0].split("<")[0] for name in dependencies] == ["trio"]


def test_the_package_imports_nothing_but_the_standard_library_and_trio() -> None:
    """A library that imported a consumer would import it twice, badly."""
    for path in sorted(SOURCE.glob("*.py")):
        for name in _imported_names(path):
            root = name.split(".")[0]
            assert root in sys.stdlib_module_names or root in ("process_kit", "trio"), (
                f"{path.name} imports {name}, which is neither the standard library, "
                "Trio nor the package"
            )


def test_the_package_does_not_import_a_consumer() -> None:
    for path in sorted(SOURCE.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "chatgpt_use" not in text
        assert "agent_isolation" not in text


def test_the_version_is_pinned_and_immutable() -> None:
    project = _config()["project"]
    assert isinstance(project, dict)
    assert project["version"] == "0.3.0"
    assert "0.3.0" in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_the_classifiers_match_the_range_the_package_claims() -> None:
    project = _config()["project"]
    assert isinstance(project, dict)
    assert project["requires-python"] == ">=3.12,<3.13"
    assert "Programming Language :: Python :: 3.12" in project["classifiers"]
    assert "Operating System :: POSIX :: Linux" in project["classifiers"]


def test_the_sdist_carries_the_sources_and_the_metadata() -> None:
    """A consumer who has no git installs the source distribution.

    So the sdist has to carry the sources and the metadata, and nothing in
    the build configuration may leave them behind. The build itself is
    proved by the wheel smoke script: it builds the sdist, checks its
    contents, installs it into a clean environment and runs a real child
    from there.
    """
    config = _config()
    assert isinstance(config, dict)
    tool = config.get("tool")
    assert isinstance(tool, dict)
    hatch = tool.get("hatch")
    assert isinstance(hatch, dict)
    build = hatch.get("build")
    assert isinstance(build, dict)
    targets = build.get("targets")
    assert isinstance(targets, dict)
    # No sdist target of its own: the default is the whole project tree,
    # which is where the sources and the metadata are.
    assert "sdist" not in targets
    for name in ("README.md", "LICENSE", "pyproject.toml"):
        assert (ROOT / name).is_file(), name
    for source in sorted(SOURCE.glob("*.py")):
        assert source.is_file(), source.name


def test_the_public_api_is_small() -> None:
    assert process_kit.__all__ == [
        "Cancellation",
        "Cancelled",
        "Capabilities",
        "Capped",
        "CaptureFailed",
        "CommandSpec",
        "DirectChild",
        "Exited",
        "IncompleteCapture",
        "LeftRunning",
        "Outcome",
        "OwnedProcessTree",
        "ProcessPolicy",
        "RawResult",
        "SpawnFailed",
        "SpawnFailureKind",
        "StreamMode",
        "TimedOut",
        "capabilities",
        "left_running_of",
        "run",
        "stop_left_running",
    ]
