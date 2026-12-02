"""The failure corpus, and who decides each case (issue #12).

`docs/failure-semantics-corpus.md` states what must happen and what must
never happen. `docs/contract/failure-corpus.json` is that file as data, and
`src/contract/corpus.rs` generates it — so the two cannot disagree.

This module is the other half of that: it checks that every case says who
decides it, and that the name is real.

* A case that a test decides names that test — the Rust reference (`test`) or
  the Python tree (`python_test`, the way pytest addresses it).
* A case that nobody decides yet names the issue that owns it (`owner`), and
  that issue is one the migration plan knows.
* A case may never claim to be automated without a test that exists.

The mapping is checked from both sides: the Rust generator writes it, this
suite verifies it. A case whose owner lands without a test fails here.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from chatgpt_use.domain.errors import AppError, ErrorKind, RequestStatus, Submitted
from chatgpt_use.domain.models import Receipt, ReceiptState, may_send

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests" / "python"
PACKAGE = ROOT / "src" / "chatgpt_use"
CORPUS_PATH = ROOT / "docs" / "contract" / "failure-corpus.json"
CORPUS_MD = ROOT / "docs" / "failure-semantics-corpus.md"
PLAN_PATH = ROOT / "docs" / "migration-plan.md"
CORPUS = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
CASES: list[dict[str, object]] = CORPUS["cases"]

#: The recovery cases issue #12 requires, and the issue that owns each of
#: them. The keyword is a word that has to stay in the case's own text: a
#: case may be reworded, but it may not stop being about the same thing.
RECOVERY_CASES: dict[str, tuple[str, str]] = {
    "7.1": ("#32", "retry"),
    "7.2": ("#32", "reattach"),
    "7.3": ("#32", "pinned"),
    "7.4": ("#32", "cooldown"),
    "7.5": ("#32", "reattach"),
    "7.6": ("#32", "observing"),
    "7.7": ("#32", "resubmitting"),
    "8.1": ("#33", "reduce"),
    "8.2": ("#33", "stale"),
    "8.3": ("#33", "max_tokens"),
    "8.4": ("#33", "resend"),
    "8.5": ("#33", "terminal error"),
    "8.6": ("#33", "multibyte"),
}

#: The recovery policies and the module names that mean "this policy landed".
#:
#: The two policies are owned by different issues and land independently: the
#: browser/page recovery (#32) and the oversized prompt recovery (#33). A
#: module that implements one of them requires the cases of THAT issue only —
#: #32 landing does not oblige #33, and the other way round.
RECOVERY_POLICIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("#33", ("reduction", "oversized")),
    ("#32", ("recovery", "reattach")),
)


# ---------------------------------------------------------------------------
# The markdown, read the way the generator reads it
# ---------------------------------------------------------------------------


def _split_row(line: str) -> list[str]:
    """The cells of one `| a | b |` row, honouring `\\|` as a literal pipe."""
    inner = line.strip()[1:-1]
    cells: list[str] = []
    cell = ""
    escaped = False
    for char in inner:
        if escaped:
            if char != "|":
                cell += "\\"
            cell += char
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "|":
            cells.append(cell.strip())
            cell = ""
        else:
            cell += char
    if escaped:
        cell += "\\"
    cells.append(cell.strip())
    return cells


def _is_separator(cell: str) -> bool:
    return bool(cell) and all(char in "-:" for char in cell)


def _markdown_cases() -> list[tuple[str, list[str]]]:
    """Every case of the markdown, as (section, cells)."""
    cases: list[tuple[str, list[str]]] = []
    section = ""
    table: list[list[str]] = []

    def flush() -> None:
        nonlocal table
        if len(table) >= 2 and all(_is_separator(cell) for cell in table[1]):
            cases.extend((section, cells) for cells in table[2:])
        table = []

    for line in CORPUS_MD.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            flush()
            section = line[3:].strip()
            continue
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            table.append(_split_row(stripped))
        else:
            flush()
    flush()
    return cases


def _test_names(path: Path) -> set[str]:
    """The names of the test functions a file defines."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and node.name.startswith("test_")
    }


def _known_issues() -> set[int]:
    """The issues the migration plan knows."""
    text = PLAN_PATH.read_text(encoding="utf-8")
    return {int(number) for number in re.findall(r"#(\d+)", text)}


# ---------------------------------------------------------------------------
# The corpus and its mapping
# ---------------------------------------------------------------------------


def test_the_markdown_and_the_json_are_the_same_corpus() -> None:
    """The JSON is generated from the markdown, so they cannot disagree."""
    rows = _markdown_cases()
    assert len(rows) == len(CASES), f"{len(rows)} cases in the markdown, {len(CASES)} in the JSON"
    for (section, cells), case in zip(rows, CASES, strict=True):
        assert case["section"] == section
        assert case["id"] == cells[0]
        if len(cells) == 3:
            # An out-of-scope case: one column of prose.
            assert case["scope"] == "out_of_scope"
            assert case["case"] == cells[1]
            continue
        assert case["scope"] == "in_scope"
        assert case["precondition"] == cells[1]
        assert case["action"] == cells[2]
        assert case["required"] == cells[3]
        assert case["forbidden"] == cells[4]
        assert case["implementation"] == cells[5]


def test_every_case_is_decided_or_owned() -> None:
    """A case nobody decides and nobody owns is a promise nobody keeps."""
    for case in CASES:
        decided = bool(case["test"]) or bool(case["python_test"])
        owned = bool(case["owner"])
        out_of_scope = case["scope"] == "out_of_scope"
        assert decided or owned or out_of_scope, f"case {case['id']} is owned by nobody"
        if decided:
            assert not case["owner"], f"case {case['id']} is decided and needs no owner"


def test_a_case_is_never_automated_without_a_test() -> None:
    """`automated` is a claim about a test, not an intention."""
    for case in CASES:
        if not case["automated"]:
            assert not case["test"] and not case["python_test"], case["id"]
            continue
        assert case["test"] or case["python_test"], case["id"]
        assert not case["reason"], f"case {case['id']} is decided and needs no reason"


def test_every_named_python_test_exists() -> None:
    """A Python test that is not there decides nothing."""
    for case in CASES:
        node_id = case["python_test"]
        if not node_id:
            continue
        file_name, _, test_name = str(node_id).partition("::")
        assert test_name, f"case {case['id']} names {node_id}, which is not a node id"
        path = ROOT / file_name
        assert path.is_file(), f"case {case['id']} names {file_name}, which does not exist"
        assert test_name in _test_names(path), (
            f"case {case['id']} names {node_id}, which is not a test"
        )


def test_every_owner_is_an_issue_the_plan_knows() -> None:
    """An owner is an issue of this repository, not a wish."""
    known = _known_issues()
    for case in CASES:
        owner = case["owner"]
        if not owner:
            continue
        match = re.match(r"#(\d+)\b", str(owner))
        assert match is not None, f"case {case['id']} names no issue: {owner}"
        assert int(match.group(1)) in known, (
            f"case {case['id']} names {owner}, which the plan lacks"
        )


def test_the_recovery_cases_the_issue_requires_are_there() -> None:
    """Issue #12 asks for thirteen recovery cases, and each has a decider.

    A case is either decided by a test in this tree, or owned by the issue
    whose policy has not landed yet — never both, and never neither. The
    keyword is a word that has to stay in the case's own text: a case may be
    reworded, but it may not stop being about the same thing.
    """
    by_id = {str(case["id"]): case for case in CASES}
    for case_id, (owner, keyword) in RECOVERY_CASES.items():
        assert case_id in by_id, f"the corpus has no case {case_id}"
        case = by_id[case_id]
        if case["python_test"]:
            assert case["automated"], f"case {case_id} names a test but is not automated"
            assert not case["owner"], f"case {case_id} is decided and needs no owner"
        else:
            assert case["owner"] == owner, f"case {case_id} is owned by {case['owner']}"
            assert not case["automated"], f"case {case_id} claims to be decided"
        text = " ".join(
            str(case[field])
            for field in ("precondition", "action", "required", "forbidden")
            if case[field]
        ).lower()
        assert keyword in text, f"case {case_id} stopped being about {keyword}"


def _policy_owner(module_name: str) -> str | None:
    """Which recovery policy does this module implement?

    `None` means the module belongs to no policy — it simply does not
    trigger the gate.
    """
    name = module_name.lower()
    for owner, keywords in RECOVERY_POLICIES:
        if any(keyword in name for keyword in keywords):
            return owner
    return None


def test_the_recovery_cases_are_decided_once_their_policy_lands() -> None:
    """The gate: when a recovery policy lands, its cases need tests.

    The recovery policies land as modules of the package. While they are not
    there, the cases stay owned by their issue — honestly unverified. The
    moment one of them is, the cases IT covers have to name a test that
    decides them, or this fails.

    The two policies are independent: #32 landing does not require the cases
    of #33, and #33 landing does not require the cases of #32.
    """
    landed: dict[str, list[str]] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        owner = _policy_owner(path.name)
        if owner is None:
            continue
        landed.setdefault(owner, []).append(path.name)
    by_id = {str(case["id"]): case for case in CASES}
    for owner, modules in landed.items():
        for case_id, (case_owner, _) in RECOVERY_CASES.items():
            if case_owner != owner:
                continue
            case = by_id[case_id]
            assert case["python_test"], (
                f"case {case_id} is owned by {owner}, whose implementation {modules} landed, "
                f"and needs a test that decides it"
            )


def test_each_recovery_policy_is_recognized_on_its_own() -> None:
    """The gate knows the two policies apart.

    A module that implements one of them must not be read as the other: the
    two issues are owned by different people and land in any order.
    """
    assert _policy_owner("page_recovery.py") == "#32"
    assert _policy_owner("browser_reattach.py") == "#32"
    assert _policy_owner("prompt_reduction.py") == "#33"
    assert _policy_owner("oversized_prompt.py") == "#33"
    assert _policy_owner("requests.py") is None


# ---------------------------------------------------------------------------
# The cases the Python tree decides
# ---------------------------------------------------------------------------


def test_an_ambiguous_submit_is_typed_and_never_resent() -> None:
    """Corpus case 3.1: a submit that may have reached ChatGPT is typed, and
    its id is never freed.

    The failure is typed `submit_unknown` (an `incomplete` outcome), and the
    receipt of such a turn does not free the id: only a failed turn that
    certainly never reached ChatGPT does.
    """
    error = AppError(
        ErrorKind.submit_unknown, "the page did not answer", submitted=Submitted.unknown
    )
    assert error.kind is ErrorKind.submit_unknown
    assert error.status is RequestStatus.incomplete
    assert error.submitted is Submitted.unknown

    receipt = Receipt(request_id="pr-42", state=ReceiptState.failed, submitted=Submitted.unknown)
    assert not may_send(receipt), "an unknown submission must never free its id"
    # A failure that certainly never reached ChatGPT does free it.
    assert may_send(Receipt(request_id="pr-42", state=ReceiptState.failed, submitted=Submitted.no))
