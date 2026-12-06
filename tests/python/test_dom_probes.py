"""The checked-in page probes are complete (issue #12).

`scripts/dom-fixtures.mjs` reads one `.js` file per probe from the directory
it is given. The probes are checked in (`scripts/probe-js`), so the DOM harness
runs on node alone.

This test is the guard against a stale set: a probe the harness runs but the
tree does not have would fail with a file-not-found error at run time, far
from the change that caused it. The other direction is guarded too: a probe
the tree has but the harness never runs is a probe nobody tests.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.dom

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "scripts" / "dom-fixtures.mjs"
PROBES = ROOT / "scripts" / "probe-js"

#: The probes the harness runs: `run("user_turns")`.
RUN_PATTERN = re.compile(r'run\("([a-z_]+)"\)')

#: Probes that exist only in the port. The checked-in baseline has no such
#: path, so there is nothing to compare them with; the Python set dumps them
#: and the harness runs them there.
PORT_ONLY = frozenset({"rejection", "project_ui", "chat_title"})


def _used_probes() -> set[str]:
    """The probes the harness runs that the baseline is supposed to have."""
    return set(RUN_PATTERN.findall(FIXTURES.read_text(encoding="utf-8"))) - PORT_ONLY


def test_the_harness_runs_probes() -> None:
    assert _used_probes(), "the fixture harness must run at least one probe"


@pytest.mark.parametrize("name", sorted(_used_probes()))
def test_every_probe_the_harness_runs_is_checked_in(name: str) -> None:
    path = PROBES / f"{name}.js"
    assert path.is_file(), f"{path.name} is missing from the checked-in probes"
    assert path.read_text(encoding="utf-8").strip(), f"{path.name} is empty"


def test_the_checked_in_probes_are_one_expression_each() -> None:
    """Every probe is an IIFE the harness can evaluate on its own."""
    for path in sorted(PROBES.glob("*.js")):
        text = path.read_text(encoding="utf-8").strip()
        assert text.startswith("(() =>"), path.name
        assert text.endswith(")()"), path.name


def test_every_checked_in_probe_is_run_by_the_harness() -> None:
    """A probe the harness never runs is a probe nobody tests.

    The other direction is checked above (a probe the harness runs must be
    checked in); this one closes the inverse: a probe added to the tree and
    forgotten in the harness would stay green here and be untested there.
    """
    harness = FIXTURES.read_text(encoding="utf-8")
    for path in sorted(PROBES.glob("*.js")):
        name = path.stem
        assert f'"{name}"' in harness, f"{path.name} is never run by the harness"
