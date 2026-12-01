"""The package layout is the boundary map (issue #11).

`docs/architecture.md` says where each layer lives and which import direction
`import-linter` enforces. This test keeps the two in step: a layer that
appears in the tree without a row in the map fails here, and a row in the map
without a layer in the tree fails too.

It does not check the *direction* — `import-linter` does that, and it is in
the gate (`mise run check`). This test only checks the shape.
"""

from __future__ import annotations

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "chatgpt_use"
MAP_PATH = Path(__file__).resolve().parents[2] / "docs" / "architecture.md"

#: The layers of the map, and whether each one is a package (a directory) or
#: a module (a file).
LAYERS: dict[str, bool] = {
    "domain": True,
    "application": True,
    "adapters": True,
    "infrastructure": True,
    "cli": False,
    "lifecycle": False,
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
