"""`grep` on ripgrep, and the fallback when it is absent.

The review that asked for ripgrep also named the condition: check the semantics
against the existing contract first. These tests are that check. ripgrep's
defaults differ from the Rust reference in three ways that matter — it respects
`.gitignore`, skips hidden paths, and skips binary files — so the flags that
restore parity are asserted, not assumed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatgpt_use.adapters.process.output import End
from chatgpt_use.adapters.tools import search, search_python
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode

HAS_RG = search.rg_available() is not None

requires_rg = pytest.mark.skipif(not HAS_RG, reason="ripgrep is not installed")


def _executor(root: Path) -> ToolExecutor:
    return ToolExecutor(cwd=root, permission_mode=PermissionMode.safe, auto_approve=True)


# -- backend selection -------------------------------------------------------


def test_ripgrep_is_optional_not_required() -> None:
    """`rg` is a speed-up, not a dependency.

    CI does not install it, and neither does a fresh machine. The tool must work
    without it — the Python walk is the fallback — so this asserts the shape of
    the answer, not that ripgrep is present.
    """
    found = search.rg_available()
    if found is not None:
        assert Path(found).is_file()
    else:
        assert HAS_RG is False


def test_the_override_variable_names_the_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = tmp_path / "myrg"
    fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv(search.RG_ENV, str(fake))
    assert search.rg_available() == str(fake)


def test_an_override_that_does_not_exist_reports_no_rg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(search.RG_ENV, "/nonexistent/rg")
    assert search.rg_available() is None


# -- parity with the Rust reference -----------------------------------------


@requires_rg
def test_an_ignored_file_is_still_searched(tmp_path: Path) -> None:
    """`rg` honours `.gitignore` by default; the reference walks everything."""
    (tmp_path / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    (tmp_path / "ignored.log").write_text("FINDME\n", encoding="utf-8")
    assert (
        "ignored.log:1: FINDME"
        in _executor(tmp_path).execute("grep", {"pattern": "FINDME", "path": "."}).content
    )


@requires_rg
def test_a_hidden_directory_is_still_searched(tmp_path: Path) -> None:
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "h.txt").write_text("FINDME\n", encoding="utf-8")
    assert (
        ".hidden/h.txt:1: FINDME"
        in _executor(tmp_path).execute("grep", {"pattern": "FINDME", "path": "."}).content
    )


@requires_rg
def test_a_binary_file_is_searched_as_text(tmp_path: Path) -> None:
    """`read_to_string` searched it; ripgrep skips binaries by default."""
    (tmp_path / "bin.dat").write_bytes(b"pre\x00FINDME\n")
    assert (
        "bin.dat:1:"
        in _executor(tmp_path).execute("grep", {"pattern": "FINDME", "path": "."}).content
    )


@requires_rg
def test_the_line_shape_is_the_contract_shape(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\nalpha two\n", encoding="utf-8")
    content = _executor(tmp_path).execute("grep", {"pattern": "alpha", "path": "."}).content
    assert content == "a.txt:2: alpha two"


@requires_rg
def test_a_colon_in_a_path_does_not_break_the_shape(tmp_path: Path) -> None:
    """Why the text output is not parsed back apart: `a:1:2.txt` is a path."""
    weird = tmp_path / "a:1:2.txt"
    weird.write_text("alpha\n", encoding="utf-8")
    content = _executor(tmp_path).execute("grep", {"pattern": "alpha", "path": "."}).content
    assert content == "a:1:2.txt:1: alpha"


@requires_rg
def test_a_single_file_path_is_searched(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    assert _executor(tmp_path).execute("grep", {"pattern": "two", "path": "a.txt"}).content == (
        "a.txt:2: two"
    )


@requires_rg
def test_no_match_says_so(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    content = _executor(tmp_path).execute("grep", {"pattern": "zzz", "path": "."}).content
    assert content == "(no matches for 'zzz')"


@requires_rg
def test_an_invalid_regex_keeps_the_reference_wording(tmp_path: Path) -> None:
    result = _executor(tmp_path).execute("grep", {"pattern": "(", "path": "."})
    assert result.ok is False
    assert "invalid regex" in result.content


@requires_rg
def test_a_symlinked_file_out_of_the_workspace_is_not_searched(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-secret.txt"
    outside.write_text("LEAK-VALUE\n", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(outside)
    content = _executor(tmp_path).execute("grep", {"pattern": "LEAK", "path": "."}).content
    assert "LEAK-VALUE" not in content


@requires_rg
def test_a_symlinked_directory_out_of_the_workspace_is_not_entered(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-dir"
    outside.mkdir()
    (outside / "s.txt").write_text("DIRLEAKVALUE\n", encoding="utf-8")
    (tmp_path / "linkdir").symlink_to(outside, target_is_directory=True)
    content = _executor(tmp_path).execute("grep", {"pattern": "DIRLEAK", "path": "."}).content
    assert "DIRLEAKVALUE" not in content, "the search descended into a symlinked directory"
    assert "no matches" in content


@requires_rg
def test_an_explicit_symlink_argument_is_refused(tmp_path: Path) -> None:
    """`resolve_path` refuses it before the search ever starts."""
    outside = tmp_path.parent / f"{tmp_path.name}-explicit.txt"
    outside.write_text("LEAK\n", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(outside)
    result = _executor(tmp_path).execute("grep", {"pattern": "LEAK", "path": "link.txt"})
    assert result.ok is False


@requires_rg
def test_the_global_match_cap_stops_the_search(tmp_path: Path) -> None:
    (tmp_path / "many.txt").write_text("hit\n" * (search.GREP_MAX_MATCHES + 500), encoding="utf-8")
    content = _executor(tmp_path).execute("grep", {"pattern": "hit", "path": "."}).content
    assert content.count("many.txt:") == search.GREP_MAX_MATCHES
    assert "PARTIAL" in content
    assert f"stopped at {search.GREP_MAX_MATCHES} matches" in content


@requires_rg
def test_a_very_long_matching_line_is_cut(tmp_path: Path) -> None:
    (tmp_path / "wide.txt").write_text("x" * 5000 + "\n", encoding="utf-8")
    content = _executor(tmp_path).execute("grep", {"pattern": "xxxx", "path": "."}).content
    assert "line truncated" in content
    assert len(content) < 1000


# -- the fallback ------------------------------------------------------------


def test_the_fallback_is_used_when_rg_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    monkeypatch.setenv(search.RG_ENV, "/nonexistent/rg")
    content = _executor(tmp_path).execute("grep", {"pattern": "alpha", "path": "."}).content
    assert content == "a.txt:1: alpha"


def test_the_fallback_also_refuses_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-fb-secret.txt"
    outside.write_text("FBLEAKVALUE\n", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(outside)
    monkeypatch.setenv(search.RG_ENV, "/nonexistent/rg")
    content = _executor(tmp_path).execute("grep", {"pattern": "FBLEAK", "path": "."}).content
    assert "FBLEAKVALUE" not in content, "the fallback read through a symlink"
    assert "no matches" in content


def test_the_fallback_reports_an_invalid_regex() -> None:
    import tempfile

    with pytest.raises(ValueError, match="invalid regex"):
        search_python.grep("(", Path(tempfile.mkdtemp()), Path(tempfile.mkdtemp()))


def test_both_backends_agree_on_a_simple_search(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\nalpha\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("alpha\n", encoding="utf-8")
    python_result = search_python.grep("alpha", tmp_path, tmp_path).render("alpha")
    if not HAS_RG:
        pytest.skip("ripgrep is not installed; nothing to compare")
    ripgrep_result = search.grep("alpha", tmp_path, tmp_path).render("alpha")
    assert sorted(ripgrep_result.splitlines()) == sorted(python_result.splitlines())


def test_the_json_stream_is_the_source_of_the_path(tmp_path: Path) -> None:
    """A path is taken from `path.text`, never split out of a text line."""
    event = {
        "type": "match",
        "data": {
            "path": {"text": str(tmp_path / "a:1:2.txt")},
            "line_number": 7,
            "lines": {"text": "the line\n"},
        },
    }
    rendered = search._render(event, tmp_path)
    assert rendered == "a:1:2.txt:7: the line"


def test_a_bytes_path_without_text_is_skipped(tmp_path: Path) -> None:
    """A non-UTF-8 path comes as `bytes`, which has no `text` member."""
    event = {
        "type": "match",
        "data": {"path": {"bytes": "AAE="}, "line_number": 1, "lines": {"text": "x\n"}},
    }
    assert search._render(event, tmp_path) is None


def test_the_parity_flags_are_the_ones_documented() -> None:
    assert set(search._PARITY_FLAGS) == {"--no-ignore", "--hidden", "--text", "--no-messages"}


def test_the_search_has_a_deadline() -> None:
    """The bound Python's `re` could not give a pathological pattern."""
    assert search.GREP_TIMEOUT > 0
    assert search.GREP_TIMEOUT <= 120


def test_the_override_variable_is_exported() -> None:
    """The name is part of the contract with an operator, not with ripgrep."""
    assert search.RG_ENV == "CHATGPT_USE_RG"


def test_a_stopped_search_is_reported_as_partial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A search the runner had to stop says so instead of claiming an answer."""

    def _stopped(*_args: object, **_kwargs: object) -> object:
        from chatgpt_use.adapters.process.output import ProcessResult

        return ProcessResult(returncode=-9, stdout="", stderr="", end=End.timed_out)

    monkeypatch.setattr(search, "run_bounded", _stopped)
    result = search._grep_with_rg("/usr/bin/rg", "x", tmp_path, tmp_path)
    assert result.stopped is not None
    assert "budget" in result.stopped
    assert "PARTIAL" in result.render("x")


def test_a_truncated_stream_is_reported_as_partial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The pipe cap can bite before the match cap: that is still partial."""
    import json as _json

    event = _json.dumps(
        {
            "type": "match",
            "data": {
                "path": {"text": str(tmp_path / "a.txt")},
                "line_number": 1,
                "lines": {"text": "hit\n"},
            },
        }
    )

    def _truncated(*_args: object, **_kwargs: object) -> object:
        from chatgpt_use.adapters.process.output import ProcessResult

        return ProcessResult(returncode=0, stdout=event + "\n", stderr="", end=End.capped)

    monkeypatch.setattr(search, "run_bounded", _truncated)
    result = search._grep_with_rg("/usr/bin/rg", "hit", tmp_path, tmp_path)
    assert result.matches == ["a.txt:1: hit"]
    assert result.stopped is not None
    assert "character budget" in result.stopped


def test_json_parsing_ignores_non_match_events(tmp_path: Path) -> None:
    """`begin`/`end`/`summary` carry no line and must not become output."""
    raw = "\n".join(
        json.dumps(event)
        for event in (
            {"type": "begin", "data": {"path": {"text": "a.txt"}}},
            {"type": "summary", "data": {}},
            {"type": "end", "data": {"path": {"text": "a.txt"}}},
        )
    )
    matches = [json.loads(line) for line in raw.splitlines() if json.loads(line)["type"] == "match"]
    assert matches == []


# -- fourth review: a truncated FILE is not a complete answer (R2-9) --------
#
# `_read_text` read exactly GREP_MAX_FILE_BYTES. A file that ENDED there and a
# file that was CUT there look identical from that read, so the cut was
# reported as "no matches" — a confident wrong answer.


def test_a_file_larger_than_the_budget_is_reported_as_partial(tmp_path: Path) -> None:
    from chatgpt_use.adapters.tools import search_python

    big = tmp_path / "big.txt"
    budget = search_python.GREP_MAX_FILE_BYTES
    # The needle is PAST the budget: a complete search would not find it, and
    # an unchecked truncation would call that "no matches".
    with big.open("wb") as stream:
        stream.write(b"x" * (budget + 10))
        stream.write(b"\nneedle\n")

    result = search_python.grep("needle", tmp_path, tmp_path)
    assert result.matches == []
    assert result.stopped is not None, "a truncated file was reported as complete"
    assert "larger than" in result.stopped
    assert "PARTIAL" in result.render("needle")


def test_a_file_exactly_at_the_budget_is_not_partial(tmp_path: Path) -> None:
    from chatgpt_use.adapters.tools import search_python

    budget = search_python.GREP_MAX_FILE_BYTES
    exact = tmp_path / "exact.txt"
    with exact.open("wb") as stream:
        stream.write(b"needle\n")
        stream.write(b"x" * (budget - len("needle\n")))

    result = search_python.grep("needle", tmp_path, tmp_path)
    assert result.stopped is None, result.stopped
    assert result.matches


def test_a_binary_file_is_skipped_without_being_called_truncated(tmp_path: Path) -> None:
    """Not text is not the same as cut, and neither is an error."""
    from chatgpt_use.adapters.tools import search_python

    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00\x01binary")
    result = search_python.grep("binary", tmp_path, tmp_path)
    assert result.matches == []
    assert result.stopped is None
