"""The gate the protocol tests have to pass (issue #12).

Issue #12 asks for protocol-level tests of the MCP and the HTTP adapters: the
official MCP SDK client against the MCP server, and a real HTTP client against
the Anthropic-compatible endpoint. Both protocol layers are in the tree now —
the servers without the browser channel behind them — and this gate is what
keeps the tests real.

The gate is a tripwire, not a wish:

* the MCP adapter is implemented when its package holds more than its
  `__init__.py`, or when that `__init__.py` declares something;
* then `tests/python/test_mcp_protocol.py` has to exist, and it has to
  *import* the adapter and use what it imports — a name in a comment or a
  string is not a test;
* it has to drive the adapter through the protocol client the issue names:
  the official MCP SDK for MCP, an HTTP client for HTTP — and it has to
  *use* that client inside a test and *call* it, not only import it;
* the same for the HTTP adapter and `tests/python/test_http_protocol.py`.

A stub adapter, or a test that only names the adapter or the client, is the
state this gate exists to forbid.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "python"
PACKAGE = ROOT / "src" / "chatgpt_use"

#: The adapter, the test module that has to exist with it, the issue that
#: owns the work, and the protocol client the test has to drive it through.
PROTOCOL_LAYERS = (
    ("mcp", "test_mcp_protocol.py", "#18", "mcp"),
    ("http", "test_http_protocol.py", "#19", "httpx"),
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


def _imported_names(tree: ast.Module, package: str) -> set[str]:
    """The names a module imports from `package`.

    `package` is a dotted path, e.g. `chatgpt_use.adapters.mcp`. An import
    of the package or of anything below it counts, and the name it binds is
    what the test has to use.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == package or module.startswith(f"{package}."):
                names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == package or alias.name.startswith(f"{package}."):
                    names.add(alias.asname or alias.name.split(".")[0])
    return names


def _imports_package(tree: ast.Module, package: str) -> bool:
    """Does the module import the package at all?"""
    return bool(_imported_names(tree, package))


def _test_functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    ]


def _uses(tree: ast.Module, names: set[str]) -> bool:
    """Is any of the imported names used inside a test function?"""
    if not names:
        return False
    for function in _test_functions(tree):
        for node in ast.walk(function):
            if isinstance(node, ast.Name) and node.id in names:
                return True
    return False


def _calls(tree: ast.Module, names: set[str]) -> bool:
    """Is any of the imported names called somewhere in the module?

    The call may sit in a helper — what matters is that the client is really
    driven, not only named.
    """
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        while isinstance(callee, ast.Attribute):
            callee = callee.value
        if isinstance(callee, ast.Name) and callee.id in names:
            return True
    return False


def _protocol_tests_exist(adapter: str, module_name: str, client: str) -> tuple[bool, str]:
    """Does the test module really exercise the adapter?

    Returns the verdict and the reason it failed, so the failure message
    says what is missing.
    """
    path = TESTS / module_name
    if not path.is_file():
        return False, f"{module_name} does not exist"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    if not _test_functions(tree):
        return False, f"{module_name} holds no test"
    package = f"chatgpt_use.adapters.{adapter}"
    imported = _imported_names(tree, package)
    if not imported:
        return False, f"{module_name} does not import {package}"
    if not _uses(tree, imported):
        return False, f"{module_name} imports {package} but never uses what it imports"
    client_names = _imported_names(tree, client)
    if not client_names:
        return False, f"{module_name} does not drive the adapter through {client}"
    if not _uses(tree, client_names):
        return False, f"{module_name} imports {client} but never uses it inside a test"
    if not _calls(tree, client_names):
        return False, f"{module_name} imports {client} but never calls it"
    return True, ""


def test_an_adapter_cannot_land_without_its_protocol_tests() -> None:
    """The protocol criterion is tracked, and the gate holds it.

    An adapter with an implementation and no protocol test is the one state
    this gate exists to forbid. A placeholder that only mentions the adapter
    is the same state in disguise: the gate wants the test to import the
    adapter, use what it imports, and talk the protocol.
    """
    for adapter, module_name, owner, client in PROTOCOL_LAYERS:
        if not _adapter_is_implemented(adapter):
            continue
        ok, reason = _protocol_tests_exist(adapter, module_name, client)
        assert ok, (
            f"the {adapter} adapter has an implementation, so it needs {module_name}: "
            f"{reason}. The protocol-level tests of issue #12 are owned by {owner}"
        )


def test_the_protocol_gate_covers_both_layers() -> None:
    """The gate is not a one-adapter gate."""
    assert {adapter for adapter, _, _, _ in PROTOCOL_LAYERS} == {"mcp", "http"}
    for _, module_name, owner, client in PROTOCOL_LAYERS:
        assert module_name.endswith(".py")
        assert owner.startswith("#")
        assert client.islower()


def test_a_placeholder_does_not_satisfy_the_gate() -> None:
    """The gate is not satisfied by a name in a comment.

    A module that only mentions the adapter, or imports it and never calls
    it, is not a protocol test — and the gate has to say so.
    """
    comment_only = ast.parse(
        'def test_nothing() -> None:\n    """adapters.mcp"""\n    assert True\n'
    )
    imported_but_unused = ast.parse(
        "from chatgpt_use.adapters.mcp import server\n"
        "def test_nothing() -> None:\n"
        "    assert True\n"
    )
    assert not _imports_package(comment_only, "chatgpt_use.adapters.mcp")
    assert _imports_package(imported_but_unused, "chatgpt_use.adapters.mcp")
    assert not _uses(imported_but_unused, {"server"})


def test_a_client_that_is_only_imported_does_not_satisfy_the_gate() -> None:
    """The protocol client has to be used inside a test, and called.

    A test that imports the client and never drives the adapter through it
    is the same state in disguise.
    """
    imported_but_unused = ast.parse("import httpx\ndef test_nothing() -> None:\n    assert True\n")
    used_but_not_called = ast.parse(
        "import httpx\ndef test_nothing() -> None:\n    assert httpx is not None\n"
    )
    called = ast.parse("import httpx\ndef test_nothing() -> None:\n    httpx.AsyncClient()\n")
    assert _imports_package(imported_but_unused, "httpx")
    assert not _uses(imported_but_unused, {"httpx"})
    assert _uses(used_but_not_called, {"httpx"})
    assert not _calls(used_but_not_called, {"httpx"})
    assert _calls(called, {"httpx"})
