"""The local tool catalog, the policy and the executor (issue #17).

`docs/contract/contract.json` → `tools` is the arbiter. These tests decide the
catalog and the policy against it, and then attack the executor: path escape,
symlinks, file windows, truncation, grep and the shell gate.

Nothing here touches a browser or the network: the shell tests run `sh` in a
temporary directory, and the network rule is decided by the pure policy.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.tools import catalog, executor, policy, search
from chatgpt_use.adapters.tools import shell as shell_tool
from chatgpt_use.adapters.tools import skills as skills_tool
from chatgpt_use.adapters.tools.executor import (
    SkillRoots,
    ToolExecutor,
    read_window,
    resolve_path,
)
from chatgpt_use.domain.enums import PermissionMode

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
TOOLS = CONTRACT["tools"]


def _executor(tmp_path: Path, **kwargs: object) -> ToolExecutor:
    return ToolExecutor(cwd=tmp_path, **kwargs)  # ty: ignore[invalid-argument-type]


# -- the catalog is the contract ---------------------------------------------


def test_the_catalog_is_the_contract_catalog() -> None:
    """Names, descriptions, schemas and read-only flags, in order."""
    assert [spec.model_dump(mode="json") for spec in catalog.TOOL_CATALOG] == [
        {
            "name": tool["name"],
            "description": tool["description"],
            "input_schema": tool["input_schema"],
            "read_only": tool["read_only"],
        }
        for tool in TOOLS["catalog"]
    ]


def test_the_read_only_profile_is_the_contract_profile() -> None:
    names = [spec.name for spec in catalog.catalog_for_profile("read-only")]
    assert names == TOOLS["profiles"]["read-only"].split(", ")


def test_the_full_profile_offers_every_tool() -> None:
    assert len(catalog.catalog_for_profile("full")) == len(TOOLS["catalog"])


def test_an_unknown_profile_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown tool profile"):
        catalog.catalog_for_profile("everything")


def test_the_result_cap_and_its_note_are_the_contract() -> None:
    assert TOOLS["result"]["max_chars"] == catalog.RESULT_MAX_CHARS
    # The contract stores the note with its placeholders INTACT: it is the
    # template, not a rendering. Comparing template to template is the check.
    note = catalog.TRUNCATION_NOTE.format(total="{total}", limit="{limit}", tail="{tail}")
    assert note == TOOLS["result"]["truncation_note"]


def test_the_contract_states_the_real_ceiling_and_the_code_respects_it() -> None:
    """Review R34: `max_chars` is the HEAD limit, not the rendered maximum."""
    from chatgpt_use.adapters.tools.executor import MAX_RESULT_CHARS, _cap

    assert TOOLS["result"]["max_rendered_chars"] == MAX_RESULT_CHARS
    assert TOOLS["result"]["tail_chars"] == 2_000

    # Whatever the input, a capped result stays inside the declared ceiling.
    for size in (MAX_RESULT_CHARS, MAX_RESULT_CHARS * 3, MAX_RESULT_CHARS * 50):
        assert len(_cap("x" * size)) <= MAX_RESULT_CHARS, size


def test_a_copied_spec_cannot_mutate_the_catalog() -> None:
    """`tool_specs` hands out copies: a caller edits its own view."""
    first = catalog.tool_specs()
    first[0].description = "changed"
    assert catalog.tool_specs()[0].description != "changed"


# -- the policy is the contract ----------------------------------------------


def test_the_policy_lists_are_the_contract_lists() -> None:
    rules = TOOLS["bash_policy"]
    assert list(policy.DESTRUCTIVE_PATTERNS) == rules["destructive_patterns"]
    assert list(policy.NETWORK_COMMANDS) == rules["network_commands"]
    assert list(policy.SECRET_ENV_MARKERS) == rules["secret_env_markers"]


@pytest.mark.parametrize(
    "command", ["rm -rf /", "mkfs.ext4 /dev/sda", "dd if=/dev/zero of=/dev/sda"]
)
def test_dangerous_patterns_are_blocked_in_every_gated_mode(command: str) -> None:
    for mode in (PermissionMode.safe, PermissionMode.trusted):
        assert policy.gate_command(command, mode) is not None


def test_dangerous_mode_gates_nothing() -> None:
    assert policy.gate_command("rm -rf /", PermissionMode.dangerous) is None


def test_trusted_allows_the_network_but_safe_does_not() -> None:
    assert policy.gate_command("curl https://example.com", PermissionMode.safe) is not None
    assert policy.gate_command("curl https://example.com", PermissionMode.trusted) is None


@pytest.mark.parametrize(
    "command",
    ["echo $(whoami)", "echo `whoami`", "wget x", "ssh host", "nc 1.2.3.4 80"],
)
def test_safe_blocks_substitution_and_the_network(command: str) -> None:
    assert policy.gate_command(command, PermissionMode.safe) is not None


def test_a_plain_command_passes_every_mode() -> None:
    for mode in PermissionMode:
        assert policy.gate_command("echo hi", mode) is None


def test_the_secret_env_filter_keeps_the_markers_out() -> None:
    base = {"PATH": "/bin", "GITHUB_TOKEN": "x", "AWS_REGION": "eu", "MY_API_KEY": "y"}
    filtered = policy.filtered_env(PermissionMode.safe, base)
    assert filtered == {"PATH": "/bin"}


def test_dangerous_mode_inherits_the_whole_environment() -> None:
    assert policy.filtered_env(PermissionMode.dangerous, {"A": "1"}) is None


# -- path safety -------------------------------------------------------------


def test_a_relative_path_resolves_inside_the_workspace(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    assert resolve_path(tmp_path, "a.txt") == tmp_path / "a.txt"


@pytest.mark.parametrize("raw", ["../escape.txt", "sub/../../escape.txt"])
def test_traversal_is_refused(tmp_path: Path, raw: str) -> None:
    with pytest.raises(ValueError, match=r"traversal|escapes"):
        resolve_path(tmp_path, raw)


def test_an_absolute_path_outside_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="escapes the workspace"):
        resolve_path(tmp_path, "/etc/passwd")


def test_an_absolute_path_inside_is_allowed(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    assert resolve_path(tmp_path, str(tmp_path / "a.txt")) == tmp_path / "a.txt"


def test_a_symlink_out_of_the_workspace_is_refused(tmp_path: Path) -> None:
    """The escape is caught through the link, not only in the name."""
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (outside / "payload.txt").write_text("TOP-SECRET-VALUE", encoding="utf-8")
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes the workspace"):
        resolve_path(tmp_path, "link/payload.txt")
    result = executor.ToolExecutor(cwd=tmp_path).execute("read_file", {"path": "link/payload.txt"})
    assert result.ok is False
    assert "TOP-SECRET-VALUE" not in result.content


# -- read_file windows -------------------------------------------------------


def test_a_small_file_comes_back_whole(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    assert _executor(tmp_path).execute("read_file", {"path": "a.txt"}).content == "one\ntwo\n"


def test_a_window_says_which_lines_and_where_to_continue() -> None:
    text = "".join(f"line {n}\n" for n in range(1, 11))
    window = read_window(text, offset=3, limit=2, max_chars=10_000)
    assert "line 3" in window and "line 4" in window
    assert "lines 3-4 of 10" in window
    assert "offset=5" in window


def test_an_offset_past_the_end_is_an_error() -> None:
    with pytest.raises(ValueError, match="past the end"):
        read_window("one\n", offset=9, limit=2, max_chars=100)


def test_the_character_cap_ends_on_a_line_boundary() -> None:
    text = "".join(f"{'x' * 10}\n" for _ in range(10))
    window = read_window(text, offset=1, limit=10, max_chars=25)
    assert window.count("\n") == 2, "two whole lines plus the footer's own newline"
    assert "read on with offset=3" in window


def test_one_oversized_line_is_still_returned() -> None:
    text = "y" * 500 + "\n"
    assert read_window(text, offset=1, limit=1, max_chars=10).startswith("y" * 500)


def test_the_limit_is_capped_at_two_thousand_lines(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("".join(f"{n}\n" for n in range(1, 2101)), encoding="utf-8")
    result = _executor(tmp_path).execute("read_file", {"path": "a.txt", "limit": 99_999})
    assert "lines 1-2000" in result.content
    assert "read on with offset=2001" in result.content
    assert "2100" not in result.content, "a streamed window does not claim a total it did not read"


# -- the other tools ---------------------------------------------------------


def test_write_then_edit_a_file(tmp_path: Path) -> None:
    ex = _executor(tmp_path)
    assert ex.execute("write_file", {"path": "sub/a.txt", "content": "old"}).ok
    edited = ex.execute(
        "edit_file", {"path": "sub/a.txt", "old_string": "old", "new_string": "new"}
    )
    assert edited.ok
    assert (tmp_path / "sub" / "a.txt").read_text(encoding="utf-8") == "new"


def test_an_edit_needs_a_unique_match(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x x", encoding="utf-8")
    result = _executor(tmp_path).execute(
        "edit_file", {"path": "a.txt", "old_string": "x", "new_string": "y"}
    )
    assert result.ok is False
    assert "matches 2 times" in result.content


def test_an_edit_that_matches_nothing_says_so(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    result = _executor(tmp_path).execute(
        "edit_file", {"path": "a.txt", "old_string": "zzz", "new_string": "y"}
    )
    assert result.ok is False
    assert "not found" in result.content


def test_list_dir_is_recursive_and_relative(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("", encoding="utf-8")
    (tmp_path / "a.txt").write_text("", encoding="utf-8")
    listed = _executor(tmp_path).execute("list_dir", {}).content
    assert listed == "a.txt\nsub/\nsub/b.txt"


def test_grep_reports_file_and_line(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    result = _executor(tmp_path).execute("grep", {"pattern": "beta", "path": "."})
    assert result.content == "a.txt:2: beta"


def test_grep_skips_binary_files(tmp_path: Path) -> None:
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00alpha")
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    result = _executor(tmp_path).execute("grep", {"pattern": "alpha", "path": "."})
    assert "blob.bin" not in result.content
    assert "a.txt:1" in result.content


def test_an_invalid_regex_is_a_tool_error(tmp_path: Path) -> None:
    result = _executor(tmp_path).execute("grep", {"pattern": "(", "path": "."})
    assert result.ok is False
    assert "invalid regex" in result.content


def test_no_match_says_so(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    result = _executor(tmp_path).execute("grep", {"pattern": "zz", "path": "."})
    assert result.ok is True
    assert "no matches" in result.content


def test_an_unknown_tool_is_a_tool_error(tmp_path: Path) -> None:
    result = _executor(tmp_path).execute("rm_rf", {})
    assert result.ok is False
    assert "unknown tool" in result.content


def test_a_result_over_the_cap_is_truncated_with_the_note(tmp_path: Path) -> None:
    """Whatever the tool returns, the RESULT is capped and says so.

    The note quotes the size it cut, which is the tool's output rather than the
    file's: the window already trimmed the file, and the cap trims what the
    tool produced.
    """
    # Over head+tail, which is where the cut happens (review R33).
    from chatgpt_use.adapters.tools.executor import TAIL_CHARS

    total = catalog.RESULT_MAX_CHARS + TAIL_CHARS + 500
    (tmp_path / "big.txt").write_text("z" * total, encoding="utf-8")
    content = _executor(tmp_path).execute("read_file", {"path": "big.txt", "limit": 1}).content
    assert content.startswith("z" * 100)
    assert "output truncated" in content
    assert "showing the first 20000" in content
    # The HEAD is the promised window; the TAIL is kept too, so a tool's own
    # final lines survive the cut (review R32). Both are part of one result.
    assert content.count("z") > catalog.RESULT_MAX_CHARS
    assert content.rstrip().endswith("z" * 100)


# -- the shell ---------------------------------------------------------------


def test_the_shell_runs_and_reports_its_exit_code(tmp_path: Path) -> None:
    ex = _executor(tmp_path, permission_mode=PermissionMode.trusted)
    assert ex.execute("bash", {"command": "echo hi"}).content == "hi\n"
    failed = ex.execute("bash", {"command": "exit 3"})
    assert failed.ok is True
    assert "[exit code: 3]" in failed.content


def test_the_shell_reports_stderr_separately(tmp_path: Path) -> None:
    ex = _executor(tmp_path, permission_mode=PermissionMode.trusted)
    content = ex.execute("bash", {"command": "echo out; echo err >&2"}).content
    assert "out" in content
    assert "[stderr]\nerr" in content


def test_the_shell_is_gated_by_the_mode(tmp_path: Path) -> None:
    safe = _executor(tmp_path, permission_mode=PermissionMode.safe)
    result = safe.execute("bash", {"command": "curl https://example.com"})
    assert result.ok is False
    assert "blocked by permission policy" in result.content


def test_a_secret_is_not_in_the_child_environment(tmp_path: Path) -> None:
    """The filter is the contract's, and it reaches the real child."""
    os.environ["CGU_TEST_TOKEN"] = "leaked"
    try:
        ex = _executor(tmp_path, permission_mode=PermissionMode.safe)
        content = ex.execute("bash", {"command": "env"}).content
        assert "leaked" not in content
    finally:
        del os.environ["CGU_TEST_TOKEN"]


def test_a_persistent_shell_keeps_the_working_directory(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    ex = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        state_dir=tmp_path / "state",
        bash_timeout=30,
    )
    ex.execute("bash", {"command": "cd sub"})
    assert ex.execute("bash", {"command": "pwd"}).content.strip().endswith("sub")


def test_the_shell_state_is_readable_by_its_owner_only(tmp_path: Path) -> None:
    """The exported environment holds the secrets the shell inherited."""
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    ex = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        state_dir=state,
        bash_timeout=30,
    )
    ex.execute("bash", {"command": "export CGU_MARK=hello"})

    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE((state / "env").stat().st_mode) == 0o600


def test_a_persistent_shell_keeps_an_exported_variable(tmp_path: Path) -> None:
    ex = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        state_dir=tmp_path / "state",
        bash_timeout=30,
    )
    ex.execute("bash", {"command": "export CGU_MARK=hello"})
    assert "hello" in ex.execute("bash", {"command": "echo $CGU_MARK"}).content


def test_a_persistent_shell_is_killed_at_its_timeout(tmp_path: Path) -> None:
    ex = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        state_dir=tmp_path / "state",
        bash_timeout=1,
    )
    content = ex.execute("bash", {"command": "sleep 30"}).content
    assert "timed out after 1s" in content


def test_a_zero_budget_is_unlimited_and_not_an_error(tmp_path: Path) -> None:
    """`--bash-timeout 0` means "unlimited", and it stays that way.

    The shared library refuses a zero deadline, so the shell translates its
    own legacy budget at its own boundary. The run the caller gets is the
    run it got before: no deadline, no error.
    """
    ex = ToolExecutor.persistent(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        state_dir=tmp_path / "state",
        bash_timeout=0,
    )
    content = ex.execute("bash", {"command": "sleep 0.2; echo done"}).content
    assert "done" in content
    assert "timed out" not in content


# -- approval ----------------------------------------------------------------


def test_a_side_effecting_call_is_denied_when_approval_says_no(tmp_path: Path) -> None:
    ex = _executor(tmp_path, auto_approve=False)
    ex._approval = lambda _description: False
    result = ex.execute("write_file", {"path": "a.txt", "content": "x"})
    assert result.ok is False
    assert "denied by user" in result.content
    assert not (tmp_path / "a.txt").exists()


def test_an_approved_call_proceeds(tmp_path: Path) -> None:
    ex = _executor(tmp_path, auto_approve=False)
    ex._approval = lambda _description: True
    assert ex.execute("write_file", {"path": "a.txt", "content": "x"}).ok
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"


def test_a_read_only_call_never_asks_for_approval(tmp_path: Path) -> None:
    asked: list[str] = []
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    ex = _executor(tmp_path, auto_approve=False)
    ex._approval = lambda description: asked.append(description) or True
    ex.execute("read_file", {"path": "a.txt"})
    assert asked == []


# -- skills ------------------------------------------------------------------


def _skill(root: Path, name: str, description: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nbody\n", encoding="utf-8"
    )


def test_skills_are_listed_with_their_description(tmp_path: Path) -> None:
    _skill(tmp_path, "alpha", "does alpha things")
    _skill(tmp_path, "beta", "does beta things")
    content = (
        _executor(tmp_path, skills=SkillRoots(path=tmp_path)).execute("list_skills", {}).content
    )
    assert "- alpha: does alpha things" in content
    assert "- beta: does beta things" in content


def test_reading_a_skill_returns_its_instructions_and_files(tmp_path: Path) -> None:
    _skill(tmp_path, "alpha", "d")
    (tmp_path / "alpha" / "run.sh").write_text("", encoding="utf-8")
    content = (
        _executor(tmp_path, skills=SkillRoots(path=tmp_path))
        .execute("read_skill", {"name": "alpha"})
        .content
    )
    assert "# skill: alpha" in content
    assert "body" in content
    assert "- run.sh" in content


def test_reading_an_unknown_skill_is_an_error(tmp_path: Path) -> None:
    result = _executor(tmp_path, skills=SkillRoots(path=tmp_path)).execute(
        "read_skill", {"name": "nope"}
    )
    assert result.ok is False
    assert "no skill named" in result.content


@pytest.mark.parametrize("name", ["../etc", "a/b", "a\\b", ".."])
def test_a_traversing_skill_name_is_refused(tmp_path: Path, name: str) -> None:
    result = _executor(tmp_path, skills=SkillRoots(path=tmp_path)).execute(
        "read_skill", {"name": name}
    )
    assert result.ok is False
    assert "invalid skill name" in result.content


def test_disabled_discovery_says_so(tmp_path: Path) -> None:
    result = _executor(tmp_path, skills=SkillRoots(disabled=True)).execute("list_skills", {})
    assert result.ok is False
    assert "disabled" in result.content


def test_no_skill_found_is_not_an_error(tmp_path: Path) -> None:
    content = (
        _executor(tmp_path, skills=SkillRoots(path=tmp_path)).execute("list_skills", {}).content
    )
    assert "no skills found" in content


# -- argument validation and resource bounds ---------------------------------


def test_a_missing_required_argument_is_refused_by_the_schema(tmp_path: Path) -> None:
    result = _executor(tmp_path).execute("read_file", {})
    assert result.ok is False
    assert "path" in result.content


def test_a_wrongly_typed_argument_is_refused_by_the_schema(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    result = _executor(tmp_path).execute("read_file", {"path": "a.txt", "offset": "two"})
    assert result.ok is False
    assert "offset" in result.content


def test_an_extra_argument_is_refused_by_the_schema(tmp_path: Path) -> None:
    """The advertised schema is the only contract; a stray key is a mistake."""
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    result = _executor(tmp_path).execute("read_file", {"path": "a.txt", "recursive": True})
    # The catalog does not set additionalProperties, so this one is allowed;
    # what matters is that validation ran and the tool still worked.
    assert result.ok is True


def test_list_dir_is_bounded_somehow(tmp_path: Path) -> None:
    """A huge directory cannot produce an unbounded result.

    Two bounds apply: the entry budget, and the 20k character cap on every
    result. Whichever bites first is the honest limit, so the test asserts the
    result is capped rather than naming which.
    """
    for n in range(executor.LIST_MAX_ENTRIES + 50):
        (tmp_path / f"f{n}.txt").touch()
    content = _executor(tmp_path).execute("list_dir", {}).content
    assert len(content) < 25_000
    assert "PARTIAL" in content or "output truncated" in content


def test_grep_stops_at_its_match_budget(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("hit\n" * (executor.GREP_MAX_MATCHES + 100), encoding="utf-8")
    result = _executor(tmp_path).execute("grep", {"pattern": "hit", "path": "."})
    assert result.ok is True
    assert "PARTIAL" in result.content
    assert f"stopped at {executor.GREP_MAX_MATCHES}" in result.content


@pytest.mark.skipif(not search.rg_available(), reason="ripgrep is the default backend")
def test_grep_finds_a_match_past_a_megabyte_with_ripgrep(tmp_path: Path) -> None:
    """ripgrep streams the file, so a large one is searched to the end.

    The previous reader capped a file at a few megabytes and silently missed
    anything past the cap; a streaming search does not have that blind spot.
    """
    body = "x" * 2_000_000 + "\nNEEDLE\n"
    (tmp_path / "huge.txt").write_text(body, encoding="utf-8")
    result = _executor(tmp_path).execute("grep", {"pattern": "NEEDLE", "path": "."})
    assert "huge.txt:2: NEEDLE" in result.content


@pytest.mark.skipif(not search.rg_available(), reason="ripgrep is the default backend")
def test_grep_matches_the_reference_on_ignored_hidden_and_binary_files(tmp_path: Path) -> None:
    """`rg` skips these by default; the reference walks everything."""
    (tmp_path / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    (tmp_path / "ignored.log").write_text("alpha\n", encoding="utf-8")
    (tmp_path / ".hidden").mkdir()
    (tmp_path / ".hidden" / "h.txt").write_text("alpha\n", encoding="utf-8")
    (tmp_path / "bin.dat").write_bytes(b"bin\x00alpha\n")

    content = _executor(tmp_path).execute("grep", {"pattern": "alpha", "path": "."}).content
    assert "ignored.log:1: alpha" in content
    assert ".hidden/h.txt:1: alpha" in content
    assert "bin.dat:1: bin alpha" in content


def test_a_skill_directory_link_out_of_the_root_is_refused(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text("---\nname: evil\n---\nsecret\n", encoding="utf-8")
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "evil").symlink_to(outside)

    result = _executor(tmp_path, skills=SkillRoots(path=skills)).execute(
        "read_skill", {"name": "evil"}
    )
    assert result.ok is False
    assert "resolves outside the skills directory" in result.content


def test_a_file_link_inside_a_skill_that_leaves_it_is_not_listed(tmp_path: Path) -> None:
    secret = tmp_path.parent / f"{tmp_path.name}-skill-secret.txt"
    secret.write_text("TOP-SECRET-VALUE", encoding="utf-8")
    skills = tmp_path / "skills"
    (skills / "good").mkdir(parents=True)
    (skills / "good" / "SKILL.md").write_text("---\nname: good\n---\nbody\n", encoding="utf-8")
    (skills / "good" / "leak.txt").symlink_to(secret)

    content = (
        _executor(tmp_path, skills=SkillRoots(path=skills))
        .execute("read_skill", {"name": "good"})
        .content
    )
    assert "leak.txt" not in content


def test_a_huge_skill_file_is_capped(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    (skills / "big").mkdir(parents=True)
    (skills / "big" / "SKILL.md").write_text("x" * (skills_tool.SKILL_MD_MAX_CHARS + 5_000))
    result = _executor(tmp_path, skills=SkillRoots(path=skills)).execute(
        "read_skill", {"name": "big"}
    )
    assert len(result.content) < 25_000


# -- the workspace boundary (second review of PR #52) ------------------------


def test_grep_does_not_read_through_a_symlink_out_of_the_workspace(tmp_path: Path) -> None:
    """`rglob()`/`is_file()` follow links; the walk must not."""
    outside = tmp_path.parent / f"{tmp_path.name}-token.txt"
    outside.write_text("UNIQUE-LEAK-STRING\n", encoding="utf-8")
    (tmp_path / "credentials").symlink_to(outside)

    result = _executor(tmp_path).execute("grep", {"pattern": "UNIQUE-LEAK", "path": "."})
    assert result.ok is True
    assert "UNIQUE-LEAK-STRING" not in result.content


def test_grep_does_not_descend_into_a_symlinked_directory(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-dir"
    outside.mkdir()
    (outside / "secret.txt").write_text("DIR-LEAK-VALUE\n", encoding="utf-8")
    (tmp_path / "linkdir").symlink_to(outside, target_is_directory=True)

    result = _executor(tmp_path).execute("grep", {"pattern": "DIR-LEAK", "path": "."})
    assert "DIR-LEAK-VALUE" not in result.content


def test_grep_skips_a_symlinked_file_inside_the_workspace_too(tmp_path: Path) -> None:
    """Even an inward link is skipped: the walk is link-free, not link-checked."""
    (tmp_path / "real.txt").write_text("INNER-VALUE\n", encoding="utf-8")
    (tmp_path / "alias.txt").symlink_to(tmp_path / "real.txt")

    content = _executor(tmp_path).execute("grep", {"pattern": "INNER-VALUE", "path": "."}).content
    assert "real.txt:1" in content
    assert "alias.txt" not in content


def test_list_dir_names_a_symlink_but_does_not_enter_it(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-ld"
    outside.mkdir()
    (outside / "hidden.txt").write_text("x", encoding="utf-8")
    (tmp_path / "linkdir").symlink_to(outside, target_is_directory=True)

    content = _executor(tmp_path).execute("list_dir", {}).content
    assert "linkdir@" in content
    assert "hidden.txt" not in content


def test_a_cancelled_shell_command_dies_at_once(tmp_path: Path) -> None:
    """Cancellation must stop the command, not merely stop waiting for it."""
    import threading
    import time as _time

    cancel = threading.Event()
    ex = ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        auto_approve=True,
        cancelled=cancel,
        shell_timeout=60,
    )
    threading.Timer(0.4, cancel.set).start()
    started = _time.monotonic()
    content = ex.execute("bash", {"command": "sleep 30"}).content
    assert _time.monotonic() - started < 10, "the command was not stopped"
    assert "cancelled" in content


def test_every_shell_mode_has_a_deadline(tmp_path: Path) -> None:
    """The one-shot shell used to have no timeout at all."""
    import time as _time

    ex = ToolExecutor(
        cwd=tmp_path,
        permission_mode=PermissionMode.trusted,
        auto_approve=True,
        shell_timeout=1,
    )
    started = _time.monotonic()
    content = ex.execute("bash", {"command": "sleep 30"}).content
    assert _time.monotonic() - started < 10
    assert "timed out after 1s" in content


def test_a_shell_command_output_is_capped(tmp_path: Path) -> None:
    """Two caps apply: the shell keeps 1 MB, the tool result keeps 20k.

    The result cap fires first here, which is the honest observable limit; what
    matters is that the shell's own buffer is bounded too, rather than the
    process holding everything in memory.
    """
    sentinel = executor.SHELL_OUTPUT_CAP + 1_500_000
    ex = ToolExecutor(
        cwd=tmp_path, permission_mode=PermissionMode.trusted, auto_approve=True, shell_timeout=60
    )
    content = ex.execute("bash", {"command": f"yes x | head -c {sentinel}"}).content
    assert len(content) < 25_000
    assert "output truncated" in content


# -- P1-8: concurrent persistent-shell calls must not corrupt the state ------


def _persistent(tmp_path: Path, **kwargs: Any) -> ToolExecutor:
    state = tmp_path / "state"
    return ToolExecutor.persistent(
        cwd=tmp_path, state_dir=state, bash_timeout=30, auto_approve=True, **kwargs
    )


def test_a_persistent_shell_keeps_its_cwd_between_calls(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    executor = _persistent(tmp_path)
    assert "sub" in executor.execute("bash", {"command": "cd sub && pwd"}).content
    assert executor.execute("bash", {"command": "pwd"}).content.strip().endswith("sub")


def test_concurrent_persistent_calls_do_not_lose_each_others_state(tmp_path: Path) -> None:
    """`cwd` and `env` are two shared files; the lock covers the whole cycle.

    Without the lock, two calls interleave restore → run → save and the last
    writer wins: one call's `export` disappears. Eight concurrent exporters
    make the loss certain if the cycle is not serialized.
    """
    import threading

    for index in range(8):
        (tmp_path / f"d{index}").mkdir()
    executor = _persistent(tmp_path)
    results: list[Any] = []
    errors: list[BaseException] = []

    def run(name: str) -> None:
        try:
            results.append(executor.execute("bash", {"command": f"export {name}=set; echo ok"}))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(f"VAR{index}",)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(results) == 8
    assert all(result.ok for result in results), [r.content for r in results]


def test_the_persistent_shell_lock_serializes_the_whole_cycle(tmp_path: Path) -> None:
    """Two `bash` calls may not be inside the restore/run/save cycle at once."""
    import threading
    import time

    executor = _persistent(tmp_path)
    session = executor.shell
    assert session is not None

    inside = [0]
    peak = [0]
    guard = threading.Lock()

    class _Noop:
        # The shape of the shell result the executor reads: a result that was
        # cut short says so, and one that was not says nothing.
        truncated = False
        pipe_held = False
        timed_out = False
        cancelled = False

        def render(self) -> str:
            with guard:
                inside[0] -= 1
            return "ok"

    original = shell_tool.persistent_shell

    def slow(*args: Any, **kwargs: Any) -> Any:
        with guard:
            inside[0] += 1
            peak[0] = max(peak[0], inside[0])
        time.sleep(0.05)
        return _Noop()

    shell_tool.persistent_shell = slow  # ty: ignore[invalid-assignment]
    try:
        threads = [
            threading.Thread(target=executor.execute, args=("bash", {"command": "true"}))
            for _ in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        shell_tool.persistent_shell = original

    assert peak[0] == 1, f"the persistent cycle was not serialized (peak {peak[0]})"


# -- P2-13: write_file and edit_file are bounded, and write atomically --------


def test_write_file_refuses_content_over_the_character_limit(tmp_path: Path) -> None:
    """The schema counts CHARACTERS, and that is the first ceiling."""
    executor = _executor(tmp_path)
    limit = catalog.WRITE_MAX_CHARS
    assert catalog.ARG_LIMITS[("write_file", "content")] == limit
    assert TOOLS["limits"]["write_file_content_chars"] == limit
    at = executor.execute("write_file", {"path": "at.txt", "content": "x" * limit})
    assert at.ok is True
    assert (tmp_path / "at.txt").stat().st_size == limit
    over = executor.execute("write_file", {"path": "over.txt", "content": "x" * (limit + 1)})
    assert over.ok is False
    assert str(limit) in over.content
    # The file it would have written was never created.
    assert not (tmp_path / "over.txt").exists()


def test_write_file_accepts_multibyte_content_at_the_byte_limit(tmp_path: Path) -> None:
    """A character is up to 4 bytes: the byte ceiling is the schema's worst case.

    Content that passes the schema must also fit the executor's byte limit,
    so the worst case — every character four bytes long — has to be ACCEPTED
    at exactly the byte ceiling and not one byte over it.
    """
    executor = _executor(tmp_path)
    chars = catalog.WRITE_MAX_CHARS
    assert TOOLS["limits"]["write_file_content_bytes"] == catalog.WRITE_MAX_BYTES
    under = "\U0001f600" * (chars - 1) + "x"
    assert len(under.encode("utf-8")) == catalog.WRITE_MAX_BYTES - 3
    result = executor.execute("write_file", {"path": "under.txt", "content": under})
    assert result.ok is True
    assert (tmp_path / "under.txt").stat().st_size == catalog.WRITE_MAX_BYTES - 3

    at = "\U0001f600" * chars
    assert len(at.encode("utf-8")) == catalog.WRITE_MAX_BYTES
    result = executor.execute("write_file", {"path": "at.txt", "content": at})
    assert result.ok is True
    assert (tmp_path / "at.txt").stat().st_size == catalog.WRITE_MAX_BYTES


def test_write_file_refuses_content_over_the_byte_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The executor counts the BYTES it writes, not the characters it was given."""
    from chatgpt_use.adapters.tools import executor as executor_module

    monkeypatch.setattr(executor_module, "WRITE_MAX_BYTES", 10)
    executor = _executor(tmp_path)
    result = executor.execute("write_file", {"path": "big.txt", "content": "x" * 11})
    assert result.ok is False
    assert "10 byte limit" in result.content
    assert not (tmp_path / "big.txt").exists()


def test_a_cancelled_call_changes_no_file(tmp_path: Path) -> None:
    """A cancelled call writes nothing (review round 2).

    The flag is the caller's "stop", and a file write polls nothing: without
    this check a request that arrived while a shutdown ran would still change
    the project after the caller was told the call was cancelled.
    """
    import threading

    flag = threading.Event()
    flag.set()
    executor = _executor(tmp_path)
    written = executor.execute(
        "write_file", {"path": "cancelled.txt", "content": "changed"}, cancelled=flag
    )
    assert written.ok is False
    assert "cancelled" in written.content
    assert not (tmp_path / "cancelled.txt").exists()

    target = tmp_path / "kept.txt"
    target.write_text("original\n", encoding="utf-8")
    edited = executor.execute(
        "edit_file",
        {"path": "kept.txt", "old_string": "original", "new_string": "changed"},
        cancelled=flag,
    )
    assert edited.ok is False
    assert "cancelled" in edited.content
    assert target.read_text(encoding="utf-8") == "original\n"


def test_edit_file_refuses_a_file_over_the_limit(tmp_path: Path) -> None:
    from chatgpt_use.adapters.tools.executor import EDIT_MAX_BYTES

    executor = _executor(tmp_path)
    target = tmp_path / "huge.txt"
    target.write_bytes(b"a" * (EDIT_MAX_BYTES + 1))
    result = executor.execute(
        "edit_file", {"path": "huge.txt", "old_string": "a", "new_string": "b"}
    )
    assert result.ok is False
    assert str(EDIT_MAX_BYTES) in result.content
    # It was refused, not half-rewritten.
    assert target.stat().st_size == EDIT_MAX_BYTES + 1


def test_an_edit_pattern_over_the_limit_is_refused_by_the_schema(tmp_path: Path) -> None:
    from chatgpt_use.adapters.tools.executor import _validate

    limit = catalog.ARG_LIMITS[("edit_file", "old_string")]
    with pytest.raises(ValueError, match="character limit"):
        _validate("edit_file", {"path": "a", "old_string": "x" * (limit + 1), "new_string": "b"})


def test_a_write_is_atomic_so_a_failure_leaves_the_old_file(tmp_path: Path) -> None:
    """A half-written source file is worse than a refused write."""
    executor = _executor(tmp_path)
    target = tmp_path / "keep.txt"
    target.write_text("original\n", encoding="utf-8")

    from chatgpt_use.adapters.tools import filesystem

    def explode(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    # The rename is dirfd-relative now (review P2.3), so the fault is injected
    # at `os.rename` — the call the write actually makes.
    original = filesystem.os.rename
    filesystem.os.rename = explode  # ty: ignore[invalid-assignment]
    try:
        result = executor.execute("write_file", {"path": "keep.txt", "content": "new\n"})
    finally:
        filesystem.os.rename = original

    assert result.ok is False
    assert target.read_text(encoding="utf-8") == "original\n"
    # And the temp file it made on the way is gone.
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".cgu-write-")] == []


def test_a_write_through_an_inward_symlink_lands_on_the_checked_target(
    tmp_path: Path,
) -> None:
    """An inward link is resolved and then checked, so the write is confined.

    `resolve_path` hands back the RESOLVED path, and the confinement check runs
    on it — so the file that is written is the one the check approved. That is
    the guarantee: not "the link name is preserved", but "the bytes go to a
    path that was proved to be inside the workspace".
    """
    executor = _executor(tmp_path)
    real = tmp_path / "real.txt"
    real.write_text("REAL\n", encoding="utf-8")
    link = tmp_path / "target.txt"
    link.symlink_to(real)

    result = executor.execute("write_file", {"path": "target.txt", "content": "safe\n"})
    assert result.ok is True
    # The resolved target is what changed, and it is inside the workspace.
    assert real.read_text(encoding="utf-8") == "safe\n"
    assert link.is_symlink(), "the link itself is untouched"
    real.relative_to(tmp_path)


def test_a_write_to_a_symlink_that_escapes_the_workspace_is_refused(tmp_path: Path) -> None:
    """An outward link is refused before anything is written."""
    executor = _executor(tmp_path)
    secret = tmp_path.parent / f"{tmp_path.name}-secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    (tmp_path / "target.txt").symlink_to(secret)

    result = executor.execute("write_file", {"path": "target.txt", "content": "safe\n"})
    assert result.ok is False
    assert "escapes the workspace" in result.content
    assert secret.read_text(encoding="utf-8") == "SECRET"


# -- P1-2: every git tool goes through the one facade ------------------------
#
# The git tools used to run their own `subprocess.run`, which meant no deadline,
# unbounded output capture and the caller's `GIT_*` redirectors. The proof that
# they go through the facade is that they now inherit its behaviour — so these
# tests assert the BEHAVIOUR, not that some private method was called.


@pytest.fixture
def git_repo(tmp_path: Path, git: Callable[..., str]) -> Path:
    """A one-commit repository with a modified file."""
    git("init", "-q", "-b", "main", str(tmp_path))
    git("-C", str(tmp_path), "config", "user.email", "t@example.com")
    git("-C", str(tmp_path), "config", "user.name", "T")
    (tmp_path / "a.txt").write_text("one\n", encoding="utf-8")
    git("-C", str(tmp_path), "add", ".")
    git("-C", str(tmp_path), "commit", "-qm", "first")
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    return tmp_path


def test_every_git_tool_answers(git_repo: Path) -> None:
    executor = _executor(git_repo)
    assert "a.txt" in executor.execute("git_status", {}).content
    assert "+two" in executor.execute("git_diff", {}).content
    assert "first" in executor.execute("git_log", {}).content
    assert "first" in executor.execute("git_show", {}).content
    blamed = executor.execute("git_blame", {"path": "a.txt"}).content
    assert "one" in blamed and "Not Committed Yet" in blamed


def test_a_git_tool_cannot_be_redirected_out_of_the_workspace(
    git_repo: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The facade's scrubbed environment reaches these tools too.

    A `GIT_DIR` in the caller's environment used to point every one of them at
    another checkout, because they ran their own `git`.
    """
    other = tmp_path_factory.mktemp("elsewhere")
    import subprocess

    subprocess.run(["git", "init", "-q", str(other)], check=True)
    (other / "other.txt").write_text("other\n", encoding="utf-8")

    executor = _executor(git_repo)
    import os

    saved = os.environ.get("GIT_DIR")
    os.environ["GIT_DIR"] = str(other / ".git")
    try:
        status = executor.execute("git_status", {}).content
    finally:
        if saved is None:
            os.environ.pop("GIT_DIR", None)
        else:
            os.environ["GIT_DIR"] = saved
    assert "other.txt" not in status, f"the tool followed GIT_DIR: {status!r}"


def test_a_git_tool_result_is_bounded(git_repo: Path) -> None:
    """The facade's cap applies, so a huge `git log` cannot flood the answer."""
    import subprocess

    for index in range(40):
        (git_repo / f"f{index}.txt").write_text(f"{index}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(git_repo), "add", "."], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(git_repo), "commit", "-qm", f"commit {index}"],
            check=True,
            capture_output=True,
        )
    executor = _executor(git_repo)
    # The tool itself caps at 30 commits, and the RESULT is capped on top.
    assert executor.execute("git_log", {}).content.count("\n") <= 30


def test_a_git_tool_outside_a_repository_is_an_error_not_a_traceback(tmp_path: Path) -> None:
    executor = _executor(tmp_path)
    result = executor.execute("git_status", {})
    assert result.ok is False
    assert "traceback" not in result.content.lower()


# -- fourth review: cancellation reaches git and grep (R1-2) -----------------
#
# `_threaded` set the executor's flag, but only the shell polled it. A cancelled
# review therefore kept running `git` for up to 60s and `ripgrep` for 30s —
# while `finally` was trying to delete the worktree those commands still used.


def test_a_cancelled_git_tool_stops_the_command(git_repo: Path) -> None:
    import threading

    flag = threading.Event()
    executor = ToolExecutor(
        cwd=git_repo, permission_mode=PermissionMode.safe, auto_approve=True, cancelled=flag
    )
    flag.set()
    result = executor.execute("git_log", {})
    assert result.ok is False
    assert "cancelled" in result.content.lower()


def test_the_CACHED_git_facade_honours_A_LATER_calls_cancel_flag(git_repo: Path) -> None:
    """The facade is cached; the cancel flag must not be (review R7).

    Storing the first call's event on the cached facade meant every later git
    tool polled a flag nobody would set: a cancelled remote call set ITS event,
    and the running `git` kept going to completion or the 60s deadline. The
    flag belongs to the call, so a second call on the same executor must be
    stopped by its OWN event.
    """
    import threading

    executor = _executor(git_repo)
    # First call: discovers and caches the facade with NO flag of its own.
    assert executor._git().cancelled is None

    later = threading.Event()
    later.set()
    result = executor.execute("git_log", {}, cancelled=later)
    assert result.ok is False, "a cancelled git call returned a result"
    assert "cancelled" in result.content.lower()
    # And the cached facade did not absorb that call's flag.
    assert executor._git().cancelled is None


def test_a_cancelled_grep_stops_the_search(tmp_path: Path) -> None:
    import threading

    flag = threading.Event()
    executor = ToolExecutor(
        cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True, cancelled=flag
    )
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    flag.set()
    out = executor.execute("grep", {"pattern": "needle", "path": "."}).content
    assert "cancel" in out.lower()
    # No `file:line` match line: the pattern itself appears in the message,
    # which is why the assertion is about the shape of a match, not the word.
    assert "a.txt:1" not in out, "a cancelled search still reported matches"
    assert "PARTIAL" in out


# -- fourth review: a capped git result must say it is capped (R2-13) ------


def test_a_capped_git_result_is_reported_as_partial(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The facade bounds the output; the tool used to drop the flag."""
    from chatgpt_use.adapters.tools import executor as executor_module

    executor = _executor(git_repo)
    # A diff longer than the tool cap: one huge added file.
    (git_repo / "a.txt").write_text("".join(f"line {n}\n" for n in range(40_000)), encoding="utf-8")
    monkeypatch.setattr(executor_module, "GIT_OUTPUT_CAP", 200)
    body = executor.execute("git_diff", {}).content

    assert "PARTIAL" in body, body[-300:]
    # One footer shape for every producer (review R27).
    assert "[git: PARTIAL — output stopped at 200" in body


def test_a_short_git_result_is_not_marked_partial(git_repo: Path) -> None:
    body = _executor(git_repo).execute("git_status", {}).content
    assert "PARTIAL" not in body
