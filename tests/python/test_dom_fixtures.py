"""The page probes, against DOM fixtures of each known ChatGPT renderer.

The fixtures live in `scripts/dom-fixtures.mjs` and run under jsdom: no
browser, no chatgpt.com. The Rust reference has always been checked this
way (`scripts/check-dom.sh`); this test does the same for the Python port,
so a probe that stops parsing, or that reads a page differently, fails here
instead of in a live session.

Node is not part of the pinned toolchain, so the test skips when it is not
there. Run `scripts/check-dom.sh` to run the same fixtures over both probe
sets, the Rust one and this one.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "scripts" / "dom-fixtures.mjs"
DUMP = REPO / "scripts" / "dump_probe_js.py"


@pytest.fixture(scope="module")
def jsdom() -> Path:
    """The jsdom installation the fixtures run against."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; run scripts/check-dom.sh for the DOM fixtures")
    deps = REPO / "target" / "dom-check" / "node_modules" / "jsdom"
    if not deps.is_dir():
        pytest.skip("jsdom is not installed; run scripts/check-dom.sh to install it")
    return deps.parent


def test_the_probes_agree_with_the_dom_fixtures(tmp_path: Path, jsdom: Path) -> None:
    """Every probe parses, and every fixture that uses one still holds."""
    probes = tmp_path / "probes"
    dumped = subprocess.run(
        [sys.executable, str(DUMP), str(probes)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dumped.returncode == 0, dumped.stdout + dumped.stderr

    # The fixture file imports jsdom by name, so it has to sit next to the
    # installation — the same copy scripts/check-dom.sh runs.
    fixtures = jsdom / "dom-fixtures.mjs"
    shutil.copy(FIXTURES, fixtures)

    result = subprocess.run(
        ["node", str(fixtures), str(probes)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FAIL" not in result.stdout, result.stdout
