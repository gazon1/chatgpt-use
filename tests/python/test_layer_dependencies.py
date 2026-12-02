"""The layers depend on exactly what the map documents (issue #12).

`pyproject.toml` states the boundaries as forbidden lists: for every layer
they name what it may **not** import. A list that forgets a layer leaves that
boundary open — a new root-level module, say, would be an undocumented
dependency of everything, and `lint-imports` would stay green.

This file states the same map as an **allowlist**: for every layer, the
layers it may depend on. Then it checks two things:

* the package really depends on that and nothing more — the graph of the
  tree, read with `grimp`, the same graph `import-linter` reads;
* the forbidden lists of `pyproject.toml` cover every layer the allowlist
  does not allow — so the lists cannot fall behind the map.

The allowlist below is the map of `docs/architecture.md`, written where a
test can read it. The two are reviewed together.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import grimp
import pytest

ROOT = Path(__file__).resolve().parents[2]

#: The marker of the two layers that may wire everything.
ALL = "*"

#: The layers of the package, and the layers each of them may depend on.
#:
#: `chatgpt_use` (the root) holds the version, and every layer may read it;
#: `chatgpt_use.__main__` is the entry point; `chatgpt_use.adapters` is the
#: package marker of the four adapters. The CLI and the composition root are
#: the wiring layers: they may import everything, because wiring is what they
#: are for.
ALLOWED: dict[str, frozenset[str] | str] = {
    "root": frozenset(),
    "__main__": frozenset({"cli"}),
    "domain": frozenset({"root"}),
    "application": frozenset({"domain", "root"}),
    "infrastructure": frozenset({"domain", "root"}),
    "adapters": frozenset({"root"}),
    "adapters.browser": frozenset({"domain", "infrastructure", "root"}),
    "adapters.tools": frozenset({"adapters.git", "application", "domain", "root"}),
    "adapters.git": frozenset({"domain", "root"}),
    "adapters.process": frozenset({"application", "domain", "root"}),
    "adapters.auth": frozenset({"application", "domain", "root"}),
    "adapters.mcp": frozenset({"application", "domain", "root"}),
    "adapters.http": frozenset({"application", "domain", "root"}),
    "cli": ALL,
    "composition": ALL,
}

#: The module path every layer owns.
PATHS: dict[str, str] = {
    "root": "chatgpt_use",
    "__main__": "chatgpt_use.__main__",
    "domain": "chatgpt_use.domain",
    "application": "chatgpt_use.application",
    "infrastructure": "chatgpt_use.infrastructure",
    "adapters": "chatgpt_use.adapters",
    "adapters.browser": "chatgpt_use.adapters.browser",
    "adapters.tools": "chatgpt_use.adapters.tools",
    "adapters.git": "chatgpt_use.adapters.git",
    "adapters.process": "chatgpt_use.adapters.process",
    "adapters.auth": "chatgpt_use.adapters.auth",
    "adapters.mcp": "chatgpt_use.adapters.mcp",
    "adapters.http": "chatgpt_use.adapters.http",
    "cli": "chatgpt_use.cli",
    "composition": "chatgpt_use.composition",
}

#: The layers that hold code and have a row in the map: the ones a layer may
#: not depend on have to be named in the forbidden lists.
TARGETS: frozenset[str] = frozenset(
    {
        "domain",
        "application",
        "infrastructure",
        "adapters.browser",
        "adapters.git",
        "adapters.tools",
        "adapters.process",
        "adapters.auth",
        "adapters.mcp",
        "adapters.http",
        "cli",
        "composition",
    }
)


def _layer_of(module: str) -> str:
    """The layer a module belongs to."""
    parts = module.split(".")
    if len(parts) == 1:
        return "root"
    if parts[1] == "adapters":
        return f"adapters.{parts[2]}" if len(parts) > 2 else "adapters"
    return parts[1]


def _covers(source: str, target: str) -> bool:
    """Does a module path cover another one?

    `chatgpt_use.adapters` covers `chatgpt_use.adapters.http`: the package
    and everything below it.
    """
    return source == target or target.startswith(f"{source}.")


@pytest.fixture(scope="module")
def graph() -> grimp.ImportGraph:
    """The import graph of the package, as `import-linter` reads it."""
    return grimp.build_graph("chatgpt_use", cache_dir=str(ROOT / "build" / "grimp"))


@pytest.fixture(scope="module")
def dependencies(graph: grimp.ImportGraph) -> dict[str, set[str]]:
    """The layers every layer imports directly.

    The map is about the imports a layer writes; what it reaches through
    another layer is the other layer's own business, and is checked there.
    """
    direct: dict[str, set[str]] = {name: set() for name in ALLOWED}
    for module in graph.modules:
        layer = _layer_of(module)
        for imported in graph.find_modules_directly_imported_by(module):
            other = _layer_of(imported)
            if other != layer:
                direct[layer].add(other)
    return direct


def test_every_module_belongs_to_a_documented_layer(graph: grimp.ImportGraph) -> None:
    """A module that no layer owns is an undocumented dependency waiting.

    A new module at the root of the package — `__main__` today — is a layer
    of its own: until the map names it, nothing may depend on it.
    """
    for module in graph.modules:
        assert _layer_of(module) in ALLOWED, f"{module} belongs to no documented layer"


def test_no_layer_depends_on_a_layer_the_map_does_not_allow(
    dependencies: dict[str, set[str]],
) -> None:
    """The dependencies of the tree are the ones the map allows."""
    for layer, allowed in ALLOWED.items():
        if isinstance(allowed, str):
            continue
        unexpected = dependencies[layer] - allowed
        assert not unexpected, f"{layer} depends on {sorted(unexpected)}"


def _contracts() -> list[dict[str, object]]:
    """The forbidden contracts of `pyproject.toml`."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    contracts = config["tool"]["importlinter"]["contracts"]
    return [contract for contract in contracts if contract["type"] == "forbidden"]


def test_the_forbidden_lists_cover_every_layer_the_map_does_not_allow() -> None:
    """The forbidden lists of `pyproject.toml` are the map, in the negative.

    Every layer a layer may not depend on has to be named in a forbidden list
    that covers it — otherwise the boundary is not enforced by `lint-imports`.
    """
    contracts = _contracts()
    for layer, allowed in ALLOWED.items():
        if isinstance(allowed, str) or layer not in TARGETS:
            continue
        path = PATHS[layer]
        sources = [
            source
            for contract in contracts
            for source in contract["source_modules"]  # type: ignore[index]
            if _covers(source, path)
        ]
        assert sources, f"no contract covers {path}"
        forbidden = [
            module
            for contract in contracts
            for source in contract["source_modules"]  # type: ignore[index]
            if _covers(source, path)
            for module in contract["forbidden_modules"]  # type: ignore[index]
        ]
        for target in TARGETS:
            if target == layer or target in allowed:
                continue
            covered = any(_covers(module, PATHS[target]) for module in forbidden)
            assert covered, f"{path} may not depend on {PATHS[target]}, but nothing forbids it"
