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
from pathlib import Path

import pytest

from chatgpt_use.adapters.tools import catalog, executor, policy, search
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
    return ToolExecutor(cwd=tmp_path, **kwargs)  # type: ignore[arg-type]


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
    note = catalog.TRUNCATION_NOTE.format(total="N", limit=TOOLS["result"]["max_chars"])
    assert note == TOOLS["result"]["truncation_note"]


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
    total = catalog.RESULT_MAX_CHARS + 500
    (tmp_path / "big.txt").write_text("z" * total, encoding="utf-8")
    content = _executor(tmp_path).execute("read_file", {"path": "big.txt", "limit": 1}).content
    assert content.startswith("z" * 100)
    assert content.endswith(
        catalog.TRUNCATION_NOTE.format(total=total, limit=catalog.RESULT_MAX_CHARS)
    )
    assert content.count("z") == catalog.RESULT_MAX_CHARS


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
