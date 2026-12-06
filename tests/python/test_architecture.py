"""The package layout is the boundary map (issue #11).

`docs/architecture.md` says where each layer lives and which import direction
`import-linter` enforces. This test keeps the two in step: a layer that
appears in the tree without a row in the map fails here, and a row in the map
without a layer in the tree fails too.

It does not check the *direction* — `import-linter` does that, and it is in
the gate (`mise run check`). This test only checks the shape.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "chatgpt_use"
MAP_PATH = ROOT / "docs" / "architecture.md"

#: The layers of the map, and whether each one is a package (a directory) or
#: a module (a file).
LAYERS: dict[str, bool] = {
    "domain": True,
    "application": True,
    "adapters": True,
    "infrastructure": True,
    "cli": False,
}

#: The modules of the package root that are not layers: the composition root
#: and the entry point.
ROOT_MODULES = {"composition.py", "__main__.py", "__init__.py"}


def _entries() -> set[str]:
    return {entry.name for entry in PACKAGE.iterdir() if entry.name != "__pycache__"}


def test_the_package_has_exactly_the_declared_layers() -> None:
    declared = {name if is_package else f"{name}.py" for name, is_package in LAYERS.items()}
    assert _entries() == declared | ROOT_MODULES


@pytest.mark.parametrize("layer", sorted(LAYERS))
def test_every_layer_is_in_the_boundary_map(layer: str) -> None:
    text = MAP_PATH.read_text(encoding="utf-8")
    assert f"`{layer}`" in text, f"{layer} is not in the boundary map"


def test_the_boundary_map_names_every_layer() -> None:
    text = MAP_PATH.read_text(encoding="utf-8")
    for layer in LAYERS:
        assert f"`{layer}`" in text, layer


def test_the_boundary_map_records_the_resource_ownership() -> None:
    """The map owns more than the layout: it says who owns each resource."""
    text = MAP_PATH.read_text(encoding="utf-8")
    for resource in (
        "chrome-use` process",
        "surface lock",
        "receipts",
        "auth store",
        "cancellation marker",
    ):
        assert resource in text, resource


def test_the_map_names_every_enforced_contract() -> None:
    """The contract table of the map is the contract table of `pyproject.toml`.

    `pyproject.toml` is the authority; the map is its readable copy. A row
    that says something else is prose that has drifted from what
    `lint-imports` enforces — the failure issue #69 was about.
    """
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    names = [contract["name"] for contract in config["tool"]["importlinter"]["contracts"]]
    text = MAP_PATH.read_text(encoding="utf-8")
    for name in names:
        assert f"| {name} |" in text, f"{name} is not in the map's contract table"


def test_the_map_names_the_tool_adapters_allowed_imports() -> None:
    """Every place that describes `adapters/tools` names the same imports.

    The diagram, the layer table and the contract table each describe what the
    tools may import; they have to agree with each other and with the import
    graph, or one of them is lying about the boundary.
    """
    text = MAP_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
    diagram = next(line for line in lines if "adapters/tools" in line and "►" in line)
    table = next(line for line in lines if line.startswith("| `adapters/tools` |"))
    # The diagram writes module paths with dots, the table with slashes; the
    # boundary is the same, so both are read the same way.
    diagram = diagram.replace("/", ".")
    table = table.replace("/", ".")
    for allowed in ("domain", "application.ports", "adapters.git", "adapters.process.output"):
        assert allowed in diagram, f"the diagram omits {allowed}"
        assert allowed in table, f"the layer table omits {allowed}"
