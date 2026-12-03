"""The Rust reference is gone, and must not come back by accident (issue #20)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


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
