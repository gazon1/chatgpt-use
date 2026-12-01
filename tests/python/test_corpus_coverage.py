"""The failure corpus, and who decides each case (issue #15).

`docs/failure-semantics-corpus.md` states what must happen and what must
never happen. `docs/contract/failure-corpus.json` is that file as data, and
`src/contract/corpus.rs` generates it — so the two cannot disagree.

This module is the Python side of the same bookkeeping: a case may only claim
to be automated when a test really decides it, and every case the port
implements has to be decided here, offline, without a browser.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORPUS_PATH = ROOT / "docs" / "contract" / "failure-corpus.json"

CORPUS: dict[str, object] = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
CASES: list[dict[str, object]] = CORPUS["cases"]  # type: ignore[assignment]

#: The issues that own the recovery cases (sections 7 and 8 of the corpus).
#: Their implementation has not landed, so their cases are honestly
#: undecided; every other in-scope case is the port's own and has to be
#: decided here.
RECOVERY_OWNERS = frozenset({"#32", "#33"})


def _test_names(path: Path) -> set[str]:
    """The names of the test functions a file declares."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    }


def _python_test(case: dict[str, object]) -> tuple[Path, str]:
    """The file and the name of the test that decides a case."""
    named = case.get("python_test")
    assert isinstance(named, str), f"case {case['id']} names no python test"
    path, _, name = named.rpartition("::")
    return ROOT / path, name


def test_every_case_that_is_decided_offline_names_a_test_that_exists() -> None:
    """A case may only claim automated coverage by a real test."""
    for case in CASES:
        if not case.get("automated"):
            continue
        assert case.get("test") or case.get("python_test"), (
            f"case {case['id']} claims to be automated, but names no test"
        )
        if not case.get("python_test"):
            continue
        path, name = _python_test(case)
        assert path.exists(), f"case {case['id']} names {path}, which does not exist"
        assert name in _test_names(path), (
            f"case {case['id']} names the test {name}, but no `def {name}` is declared in {path}"
        )


def test_every_case_in_scope_is_decided_by_a_test_in_this_tree() -> None:
    """The port implements every in-scope case, so every one of them is
    decided here — offline, with a fake page and no browser.

    The exception is a case an issue still owns: the recovery policies have
    not landed yet, and their cases say so instead of claiming a test. An
    owner that is not one of those issues would be a way to dodge the gate,
    so it fails here.
    """
    for case in CASES:
        if case.get("scope") != "in_scope":
            continue
        owner = case.get("owner")
        if owner:
            assert owner in RECOVERY_OWNERS, (
                f"case {case['id']} is owned by {owner}, which owns no recovery policy"
            )
            continue
        path, name = _python_test(case)
        assert path.exists(), (
            f"case {case['id']} is in scope, but no python test decides it ({path} does not exist)"
        )
        assert name in _test_names(path), (
            f"case {case['id']} is in scope, but no `def {name}` is declared in {path}"
        )


def test_a_case_that_nobody_decides_says_why() -> None:
    """A case that is not decided offline says why — an unverified case is
    said to be unverified, not quietly counted as a pass."""
    for case in CASES:
        if case.get("automated"):
            continue
        reason = case.get("reason")
        assert isinstance(reason, str) and reason.strip(), (
            f"case {case['id']} is not decided by a test and says no reason"
        )
