"""Every boundary of the map really breaks `lint-imports` (issue #12).

The contracts in `pyproject.toml` are an allowlist: for every layer they name
everything the layer may NOT import. A forbidden module that does not exist,
or a boundary that no contract covers, would keep the suite green while the
boundary is open.

This test breaks each edge of the map on purpose — in a copy of the package,
never in the tree — and expects the contract that the map names for that edge
to be the one that breaks.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: The edges of the boundary map, and the import that breaks each one.
EDGES: list[tuple[str, str, str]] = [
    ("domain is self-contained", "domain/errors.py", "from chatgpt_use import application"),
    (
        "application depends on the domain only",
        "application/requests.py",
        "from chatgpt_use import infrastructure",
    ),
    (
        "infrastructure depends on the domain only",
        "infrastructure/paths.py",
        "from chatgpt_use.adapters import browser",
    ),
    (
        "the browser adapter depends on the domain and the infrastructure only",
        "adapters/browser/__init__.py",
        "from chatgpt_use.adapters import mcp",
    ),
    (
        "the browser adapter depends on the domain and the infrastructure only",
        "adapters/browser/__init__.py",
        "from chatgpt_use import cli",
    ),
    (
        "the tool adapter depends on the domain, the ports and the git facade only",
        "adapters/tools/__init__.py",
        "from chatgpt_use import infrastructure",
    ),
    (
        "the git adapter depends on the domain only",
        "adapters/git/__init__.py",
        "from chatgpt_use import application",
    ),
    (
        "the process and auth adapters depend on the domain and the ports only",
        "adapters/process/__init__.py",
        "from chatgpt_use.adapters import tools",
    ),
    (
        "the protocol adapters depend on the application and the domain only",
        "adapters/mcp/__init__.py",
        "from chatgpt_use.adapters import http",
    ),
    (
        "the protocol adapters depend on the application and the domain only",
        "adapters/http/__init__.py",
        "from chatgpt_use.adapters import mcp",
    ),
]

#: The work happens in a clean interpreter, against the copy: the package of
#: the tree is already imported here, and `grimp` has to read the copy.
_LINT = """
import json
import sys
from pathlib import Path

from importlinter.configuration import configure

configure()

from importlinter.application.use_cases import create_report, lint_imports, read_user_options

tmp = Path(sys.argv[1])
edges = json.loads(sys.argv[2])
config = str(tmp / "pyproject.toml")
baseline = lint_imports(config_filename=config, cache_dir=str(tmp / "cache-baseline"))
results = []
for index, (contract, relative, import_line) in enumerate(edges):
    target = tmp / "src" / "chatgpt_use" / relative
    original = target.read_text(encoding="utf-8")
    target.write_text(original + "\\n" + import_line + "\\n", encoding="utf-8")
    options = read_user_options(config)
    report = create_report(options, cache_dir=str(tmp / f"cache-{index}"))
    broken = [name.name for name, check in report.get_contracts_and_checks() if not check.kept]
    target.write_text(original, encoding="utf-8")
    results.append({"contract": contract, "broken": broken,
                    "invalid": sorted(report.invalid_contract_options)})
print("RESULT " + json.dumps({"baseline": baseline, "edges": results}))
"""


@dataclass(frozen=True)
class Edge:
    """What one broken edge did."""

    contract: str
    broken: list[str]
    invalid: list[str]


@dataclass(frozen=True)
class Linting:
    """The result of the whole run."""

    baseline: bool
    edges: list[Edge]


@pytest.fixture(scope="module")
def linting(tmp_path_factory: pytest.TempPathFactory) -> Linting:
    """Break every edge of the map in a copy of the package, and report it."""
    tmp_path = tmp_path_factory.mktemp("edges")
    shutil.copytree(ROOT / "src" / "chatgpt_use", tmp_path / "src" / "chatgpt_use")
    shutil.copy(ROOT / "pyproject.toml", tmp_path / "pyproject.toml")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path / "src"), *([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])]
    )
    finished = subprocess.run(
        [sys.executable, "-c", _LINT, str(tmp_path), json.dumps(EDGES)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert finished.returncode == 0, finished.stderr
    marker = [line for line in finished.stdout.splitlines() if line.startswith("RESULT ")]
    assert marker, finished.stdout
    reported = json.loads(marker[-1][len("RESULT ") :])
    return Linting(
        baseline=bool(reported["baseline"]),
        edges=[Edge(**edge) for edge in reported["edges"]],
    )


def test_the_tree_itself_keeps_every_contract(linting: Linting) -> None:
    """The copy of the tree, untouched, keeps every contract."""
    assert linting.baseline is True


def test_every_documented_boundary_breaks_its_contract(linting: Linting) -> None:
    """A boundary that nothing breaks is a boundary that is not enforced."""
    for edge, result in zip(EDGES, linting.edges, strict=True):
        contract = edge[0]
        assert contract in result.broken, f"{contract} does not break: {result.broken}"
        assert not result.invalid, f"a contract is invalid: {result.invalid}"
