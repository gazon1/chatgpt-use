"""The cutover of #20: the Rust reference is gone, and it was gone legitimately.

The cutover had a condition — the Python tree decides what the reference
decided — and it has a consequence that has to stay reversible: the reference
is not destroyed together with the crate, it is pinned.

All three are checked here, so none of them can rot:

- every parity gate that gates the cutover is named in the migration plan
  with the pytest node IDs that decide it, and every one of those node IDs
  resolves to a test that is in this tree — and, for a gate about a part of
  the contract, to a test the contract coverage map holds to that part. A
  gate whose deciding test is gone is a gate that is not green, and a
  cutover without green gates is the thing this plan forbids.
- the removal is #20's own work: one commit, on this branch, with the crate
  still there the commit before it.
- the reference is still reachable at the pinned baseline commit, so a
  comparison or a restore is one `git worktree` away.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

from test_contract_coverage import COVERED

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "python"
PLAN = ROOT / "docs" / "migration-plan.md"

#: The commit the Rust reference is pinned at: the tip of `main` before
#: this branch. It holds the whole crate — the sources, `Cargo.lock` and
#: the contract the crate generated — so the reference is a checkout away and
#: not a reconstruction.
RUST_BASELINE = "decf84581bac0c05dfb45b68c74f0af40f14bfe2"

#: A row of the gate table: `| P1 | ... |`.
_GATE_ROW = re.compile(r"^\| (P\d+) \| (.*)$")

#: A node ID as the plan writes it: `tests/python/test_x.py::test_y`.
_NODE_ID = re.compile(r"tests/python/(test_[a-z0-9_]+\.py)::(test_[a-z0-9_]+)")

#: The contract section each gate decides. The three gates with no section of
#: their own are decided by their own fixtures: the failure corpus, the
#: process behavior and the install flow.
GATE_SECTIONS: dict[str, str | None] = {
    "P1": "cli",
    "P2": "cli",
    "P3": "envelopes",
    "P4": "exit_codes",
    "P5": "receipts",
    "P6": None,
    "P7": "delegation",
    "P8": "tools",
    "P9": "mcp",
    "P10": "serve",
    "P11": "oauth",
    "P12": "paths",
    "P13": None,
    "P14": None,
}


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    """A git command in this repository, without failing on a missing object."""
    return subprocess.run(("git", *args), cwd=ROOT, capture_output=True, text=True, check=False)


def _gate_rows() -> dict[str, str]:
    """The gate table of the plan: every gate and the row that names its tests."""
    rows: dict[str, str] = {}
    for line in PLAN.read_text(encoding="utf-8").splitlines():
        match = _GATE_ROW.match(line)
        if match is not None:
            rows[match.group(1)] = match.group(2)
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


def _covered_by_the_contract(section: str) -> set[str]:
    """The node IDs the contract coverage map holds to this section."""
    return {
        node_id
        for key, node_ids in COVERED.items()
        if key == section or key.startswith(f"{section}.")
        for node_id in node_ids
    }


def test_there_is_no_rust_crate() -> None:
    """One implementation, not two.

    The crate was removed when the Python port became the implementation. A
    `Cargo.toml` reappearing would mean a second implementation to keep in step,
    which is the cost this removal paid off — so it fails here rather than being
    noticed months later.
    """
    assert not (ROOT / "Cargo.toml").exists()
    assert not (ROOT / "Cargo.lock").exists()
    assert not (ROOT / "build.rs").exists()
    assert list(ROOT.glob("src/*.rs")) == []
    assert list(ROOT.glob("tests/*.rs")) == []


def test_ci_runs_no_cargo_job() -> None:
    """The gate is green without a Rust toolchain, so CI must not need one."""
    workflow = ROOT / ".github" / "workflows" / "ci.yml"
    text = workflow.read_text(encoding="utf-8")
    assert "cargo" not in text, "a cargo step survived in ci.yml"
    assert "rust-toolchain" not in text


def test_the_contract_is_maintained_in_this_tree() -> None:
    """It used to be generated from the crate; now the tests are what hold it.

    The coupling that replaced the generator: the version the package declares
    is the version the JSON says.
    """
    import json

    import chatgpt_use

    contract = json.loads(
        (ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8")
    )
    assert contract["contract_version"] == chatgpt_use.CONTRACT_VERSION


def test_every_parity_gate_names_the_test_that_decides_it() -> None:
    """The condition the cutover had, checked instead of asserted.

    A gate is a check, not a feeling: the plan names it, the plan names the
    pytest node IDs that decide it, and every one of those node IDs has to
    resolve to a test that is in this tree. A gate that is about a part of
    the contract also has to be decided by a test the coverage map holds to
    that part — so a file that kept an unrelated test cannot stand in for a
    gate that lost its own.
    """
    rows = _gate_rows()
    assert sorted(rows, key=lambda gate: int(gate[1:])) == [f"P{index}" for index in range(1, 15)]
    assert set(GATE_SECTIONS) == set(rows), "the gate sections and the gate table disagree"
    for gate, row in rows.items():
        node_ids = _NODE_ID.findall(row)
        assert node_ids, f"{gate} names no test node ID"
        for file_name, test_name in node_ids:
            path = TESTS / file_name
            assert path.is_file(), f"{gate} names a test file that is not there: {file_name}"
            assert test_name in _test_names(path), (
                f"{gate} names a test that is not there: {file_name}::{test_name}"
            )
        section = GATE_SECTIONS[gate]
        if section is None:
            continue
        covered = _covered_by_the_contract(section)
        assert any(f"{file_name}::{test_name}" in covered for file_name, test_name in node_ids), (
            f"{gate} is not decided by a test the coverage map holds to '{section}'"
        )


def test_the_oauth_gate_is_decided_by_the_sdk_tests() -> None:
    """P11 was the gate that was open when the crate was deleted.

    It is closed now: the remote MCP server serves the authorization server
    with the official SDK, and these tests decide it.
    """
    assert (
        "tests/python/test_mcp_oauth.py::test_the_authorization_code_becomes_an_access_token"
        in _gate_rows()["P11"]
    )


def test_the_crate_went_in_one_commit_of_issue_twenty() -> None:
    """The removal is #20's work, and it went in as one commit.

    Issue #21 reserves the deletion of the Rust sources for #20 — "Rust
    source is deleted only in this final cutover issue" — and #20 is closed.
    The commit that removed the crate says so in its own subject, it is on
    this branch, and the crate was still there the commit before it. So the
    removal is the cutover issue's own work, not another issue's change that
    happened to take the reference with it.
    """
    history = _git("log", "--format=%H%x09%s", "--", "Cargo.toml").stdout.splitlines()
    cutover = [
        line.split("\t", 1)
        for line in history
        if "remove the Rust crate" in line and "(#20)" in line
    ]
    assert cutover, "no commit of #20 removed the crate"
    commit = cutover[0][0]
    assert _git("merge-base", "--is-ancestor", commit, "HEAD").returncode == 0, (
        "the commit that removed the crate is not on this branch"
    )
    tree = _git("ls-tree", "--name-only", commit).stdout.splitlines()
    assert "Cargo.toml" not in tree
    parent = _git("rev-parse", f"{commit}^").stdout.strip()
    parent_tree = _git("ls-tree", "--name-only", parent).stdout.splitlines()
    assert "Cargo.toml" in parent_tree, "the crate went in more than one commit"
    assert commit[:7] in PLAN.read_text(encoding="utf-8"), (
        "the plan does not name the commit the crate went in"
    )


def test_the_rust_reference_is_still_reachable() -> None:
    """The crate was removed from the tree, not from the history.

    The removal is what #20 asked for. The reference is still a checkout away
    at the pinned baseline commit, so a behavior that turns out to be wrong
    after the merge can be compared with the reference that decided it — or
    restored from it — without reconstructing anything.
    """
    assert RUST_BASELINE in PLAN.read_text(encoding="utf-8"), (
        "the plan does not pin the Rust baseline"
    )
    verified = _git("rev-parse", "--verify", f"{RUST_BASELINE}^{{commit}}")
    assert verified.returncode == 0, (
        f"the pinned Rust baseline {RUST_BASELINE} is not in this checkout: "
        "fetch the history (git fetch --unshallow)"
    )
    listing = _git("ls-tree", "-r", "--name-only", RUST_BASELINE).stdout.splitlines()
    assert "Cargo.toml" in listing
    assert "Cargo.lock" in listing
    assert sum(1 for name in listing if name.endswith(".rs")) >= 30
