"""The gates that were open when the crate was deleted: #53 and #62.

Issue #21 reserves the deletion of the Rust sources for #20, and #20's
acceptance criteria say the deletion happens only there. So the cutover is
allowed to be in this branch only if the gates that were still open at the
time are closed.

Two of them were: the safe isolated review workspace (#53) and the safe work
retry policy (#62). This file is the check, not the claim:

- the plan names every acceptance criterion of #53 and #62, and the pytest
  node ID that decides it;
- every one of those node IDs resolves to a test that is in this tree;
- every criterion has one, so a criterion cannot quietly lose its evidence.

A criterion that loses its deciding test fails here, exactly as a parity
gate that loses its deciding test fails in `test_no_rust_crate.py`.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "python"
PLAN = ROOT / "docs" / "migration-plan.md"

#: A row of the cutover gate table: `| 53.1 | ... | ... |`.
_CUTOVER_ROW = re.compile(r"^\| (53|62)\.(\d+) \| (.*)$")

#: A node ID as the plan writes it: `tests/python/test_x.py::test_y`.
_NODE_ID = re.compile(r"tests/python/(test_[a-z0-9_]+\.py)::(test_[a-z0-9_]+)")

#: How many acceptance criteria each issue has. The tables have to name all
#: of them: a criterion that is dropped from the table is a criterion that
#: stops being a gate.
CRITERION_COUNTS = {"53": 17, "62": 8}


def _cutover_rows() -> dict[str, list[str]]:
    """The cutover gate tables: every row, by issue."""
    rows: dict[str, list[str]] = {"53": [], "62": []}
    for line in PLAN.read_text(encoding="utf-8").splitlines():
        match = _CUTOVER_ROW.match(line)
        if match is not None:
            rows[match.group(1)].append(match.group(3))
    return rows


def _test_names(path: Path) -> set[str]:
    """The names of the test functions a file defines."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    }


def test_every_cutover_criterion_is_named() -> None:
    """Both gates are named, criterion by criterion.

    A gate that is only summarised ("the workspace is safe") cannot be
    checked, and a criterion that is missing from the table is a criterion
    that no longer decides anything.
    """
    rows = _cutover_rows()
    for issue, expected in CRITERION_COUNTS.items():
        assert len(rows[issue]) == expected, (
            f"the plan names {len(rows[issue])} criteria of #{issue}, expected {expected}"
        )


def test_every_cutover_criterion_names_the_test_that_decides_it() -> None:
    """Every criterion points at a test that is in this tree.

    The node ID has to name a test function that exists: a table that points
    at a test which was renamed or deleted is a table of claims, not of
    evidence.
    """
    for issue, rows in _cutover_rows().items():
        for row in rows:
            node_ids = _NODE_ID.findall(row)
            assert node_ids, f"#{issue}: a criterion names no test node ID: {row}"
            for file_name, test_name in node_ids:
                path = TESTS / file_name
                assert path.is_file(), f"#{issue}: no such test file: {file_name}"
                assert test_name in _test_names(path), (
                    f"#{issue}: no such test: {file_name}::{test_name}"
                )
