"""The cutover of #20: the Rust reference is gone, and it was gone legitimately.

The cutover had a condition — the Python tree decides what the reference
decided — and it has a consequence that has to stay reversible: the reference
is not destroyed together with the crate, it is pinned.

Both are checked here, so neither can rot:

- every parity gate that gates the cutover is named in the migration plan,
  and each of them names the test file that decides it. That file has to
  exist, or the gate is not green and the cutover was premature.
- the reference is still reachable at the pinned baseline commit, so a
  comparison or a restore is one `git worktree` away.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "python"
PLAN = ROOT / "docs" / "migration-plan.md"

#: The commit the Rust reference is pinned at: the tip of `main` before
#: this branch. It holds the whole crate — the sources, `Cargo.lock` and
#: the contract the crate generated — so the reference is a checkout away and
#: not a reconstruction.
RUST_BASELINE = "decf84581bac0c05dfb45b68c74f0af40f14bfe2"


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    """A git command in this repository, without failing on a missing object."""
    return subprocess.run(("git", *args), cwd=ROOT, capture_output=True, text=True, check=False)


def _gate_rows() -> dict[str, str]:
    """The gate table of the plan: every gate and the row that names its test."""
    rows: dict[str, str] = {}
    for line in PLAN.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\| (P\d+) \| (.*)$", line)
        if match is not None:
            rows[match.group(1)] = match.group(2)
    return rows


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
    test file that decides it, and that file has to be in this tree. A gate
    whose test is gone is a gate that is not green, and a cutover without
    green gates is the thing this plan forbids.
    """
    rows = _gate_rows()
    assert sorted(rows, key=lambda gate: int(gate[1:])) == [f"P{index}" for index in range(1, 15)]
    for gate, row in rows.items():
        files = re.findall(r"tests/python/(test_[a-z0-9_]+\.py)", row)
        assert files, f"{gate} names no test file"
        for name in files:
            assert (TESTS / name).is_file(), f"{gate} names a test that is not there: {name}"


def test_the_oauth_gate_is_decided_by_the_sdk_tests() -> None:
    """P11 was the gate that was open when the crate was deleted.

    It is closed now: the remote MCP server serves the authorization server
    with the official SDK, and these tests decide it.
    """
    assert "tests/python/test_mcp_oauth.py" in _gate_rows()["P11"]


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
