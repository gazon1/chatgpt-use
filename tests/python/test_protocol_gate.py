"""The gate the protocol tests have to pass (issue #12).

Issue #12 asks for protocol-level tests of the MCP and the HTTP adapters:
the official MCP SDK's in-memory client/server, and the HTTP contract tests.
Neither adapter exists yet — they arrive with #18 and #19 — so the criterion
cannot be closed here. What *can* be done offline is to make it impossible to
forget: the moment an adapter has an implementation, this gate fails until
the protocol tests that exercise it are in the tree.

The gate is a tripwire, not a wish:

* the MCP adapter is implemented when its package holds more than its
  `__init__.py`, or when that `__init__.py` declares something;
* then `tests/python/test_mcp_protocol.py` has to exist, hold at least one
  test, and talk about the MCP adapter;
* the same for the HTTP adapter and `tests/python/test_http_protocol.py`.

While the adapters are empty, the gate passes and the criterion stays open —
it is tracked in `docs/testing.md` and in the contract map, which owns those
parts of the contract with #18 and #19.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "python"
PACKAGE = ROOT / "src" / "chatgpt_use"

#: The adapter, the test module that has to exist with it, and the issue that
#: owns the work.
PROTOCOL_LAYERS = (
    ("mcp", "test_mcp_protocol.py", "#18"),
    ("http", "test_http_protocol.py", "#19"),
)


def _adapter_is_implemented(name: str) -> bool:
    """Does the adapter package hold an implementation yet?"""
    package = PACKAGE / "adapters" / name
    if not package.is_dir():
        return False
    for module in package.glob("*.py"):
        if module.name != "__init__.py":
            return True
        tree = ast.parse(module.read_text(encoding="utf-8"))
        if any(
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
            for node in tree.body
        ):
            return True
    return False


def _protocol_tests_exist(module_name: str, adapter: str) -> bool:
    """Is there a test module that exercises the adapter?"""
    path = TESTS / module_name
    if not path.is_file():
        return False
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    tests = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    ]
    if not tests:
        return False
    return f"adapters.{adapter}" in source or f"adapters/{adapter}" in source


def test_an_adapter_cannot_land_without_its_protocol_tests() -> None:
    """The protocol criterion is tracked, and the gate holds it.

    An adapter with an implementation and no protocol test is the one state
    this gate exists to forbid.
    """
    for adapter, module_name, owner in PROTOCOL_LAYERS:
        if not _adapter_is_implemented(adapter):
            continue
        assert _protocol_tests_exist(module_name, adapter), (
            f"the {adapter} adapter has an implementation, so it needs {module_name}: "
            f"the protocol-level tests of issue #12 are owned by {owner}"
        )


def test_the_protocol_gate_covers_both_layers() -> None:
    """The gate is not a one-adapter gate."""
    assert {adapter for adapter, _, _ in PROTOCOL_LAYERS} == {"mcp", "http"}
    for _, module_name, owner in PROTOCOL_LAYERS:
        assert module_name.endswith(".py")
        assert owner.startswith("#")
