"""Skill discovery and reading, as their own module.

These exercise `adapters/tools/skills.py` directly rather than through the
executor, so the module is covered as the unit it is now. The boundary tests
matter most: the skill root is deliberately outside the workspace, so a link out
of it would turn `read_skill` into an unrestricted file reader.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from chatgpt_use.adapters.tools import skills
from chatgpt_use.domain.enums import PermissionMode

SKILL_MD = "---\nname: {name}\ndescription: {description}\n---\n\nbody\n"


def _skill(root: Path, name: str, description: str = "does a thing") -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        SKILL_MD.format(name=name, description=description), encoding="utf-8"
    )
    return skill_dir


@pytest.fixture
def root(tmp_path: Path) -> Path:
    directory = tmp_path / "skills"
    directory.mkdir()
    return directory


# -- the root ----------------------------------------------------------------


def test_a_configured_path_is_the_root(root: Path) -> None:
    assert skills.skills_dir(skills.SkillRoots(path=root)) == root


def test_no_path_means_the_conventional_root() -> None:
    found = skills.skills_dir(skills.SkillRoots())
    assert found is not None
    assert found.name == "skills"
    assert found.parent.name == ".claude"


def test_disabled_means_no_root() -> None:
    assert skills.skills_dir(skills.SkillRoots(disabled=True)) is None


def test_the_home_directory_is_honoured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert skills.skills_dir(skills.SkillRoots()) == tmp_path / ".claude" / "skills"


# -- list_skills -------------------------------------------------------------


def test_a_disabled_server_refuses_both_tools() -> None:
    disabled = skills.SkillRoots(disabled=True)
    with pytest.raises(skills.DiscoveryDisabled, match="disabled"):
        skills.list_skills(disabled)
    with pytest.raises(skills.DiscoveryDisabled, match="disabled"):
        skills.read_skill(disabled, "anything")


def test_skills_are_listed_sorted_with_their_description(root: Path) -> None:
    _skill(root, "zeta", "last alphabetically")
    _skill(root, "alpha", "first alphabetically")
    content = skills.list_skills(skills.SkillRoots(path=root))
    assert "- alpha: first alphabetically" in content
    assert content.index("alpha") < content.index("zeta")
    assert "2 skills available" in content


def test_an_empty_root_says_so(root: Path) -> None:
    assert "no skills found" in skills.list_skills(skills.SkillRoots(path=root))


def test_a_directory_without_skill_md_is_not_a_skill(root: Path) -> None:
    (root / "not-a-skill").mkdir()
    (root / "not-a-skill" / "README.md").write_text("x", encoding="utf-8")
    assert "no skills found" in skills.list_skills(skills.SkillRoots(path=root))


def test_a_skill_md_symlink_is_not_listed(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("---\nname: evil\n---\n", encoding="utf-8")
    (root / "evil").mkdir()
    (root / "evil" / "SKILL.md").symlink_to(outside)
    assert "no skills found" in skills.list_skills(skills.SkillRoots(path=root))


def test_a_skill_directory_link_out_is_not_listed(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text(
        SKILL_MD.format(name="evil", description="d"), encoding="utf-8"
    )
    (root / "evil").symlink_to(outside)
    assert "no skills found" in skills.list_skills(skills.SkillRoots(path=root))


def test_an_unreadable_root_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="cannot read skills dir"):
        skills.list_skills(skills.SkillRoots(path=tmp_path / "missing"))


# -- read_skill --------------------------------------------------------------


def test_a_skill_is_returned_with_its_files(root: Path) -> None:
    skill_dir = _skill(root, "alpha")
    (skill_dir / "run.sh").write_text("", encoding="utf-8")
    content = skills.read_skill(skills.SkillRoots(path=root), "alpha")
    assert "# skill: alpha" in content
    assert "body" in content
    assert "- run.sh" in content
    # `SKILL.md` itself is one of the skill's files; 2 = SKILL.md + run.sh.
    assert "2 total" in content


@pytest.mark.parametrize("name", ["../escape", "a/b", "a\\b", ".."])
def test_a_traversing_name_is_refused(root: Path, name: str) -> None:
    with pytest.raises(ValueError, match="invalid skill name"):
        skills.read_skill(skills.SkillRoots(path=root), name)


def test_an_unknown_skill_names_the_problem(root: Path) -> None:
    with pytest.raises(ValueError, match="no skill named"):
        skills.read_skill(skills.SkillRoots(path=root), "nope")


def test_a_skill_md_that_is_a_link_is_refused(root: Path, tmp_path: Path) -> None:
    """The directory passes; the file inside it must be checked too."""
    secret = tmp_path / "secret.md"
    secret.write_text("TOP-SECRET-VALUE", encoding="utf-8")
    (root / "evil").mkdir()
    (root / "evil" / "SKILL.md").symlink_to(secret)

    with pytest.raises(ValueError, match="leaves the skill root"):
        skills.read_skill(skills.SkillRoots(path=root), "evil")


def test_a_skill_directory_link_out_is_refused(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text("SECRET-BODY", encoding="utf-8")
    (root / "evil").symlink_to(outside)

    with pytest.raises(ValueError, match="resolves outside the skills directory"):
        skills.read_skill(skills.SkillRoots(path=root), "evil")


def test_a_file_link_inside_a_skill_that_leaves_it_is_not_listed(
    root: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("leak", encoding="utf-8")
    skill_dir = _skill(root, "alpha")
    (skill_dir / "leak.txt").symlink_to(secret)

    content = skills.read_skill(skills.SkillRoots(path=root), "alpha")
    assert "leak.txt" not in content
    assert "1 total" in content, "only SKILL.md itself remains"


def test_a_file_link_inside_a_skill_that_stays_in_it_is_listed(root: Path) -> None:
    skill_dir = _skill(root, "alpha")
    (skill_dir / "target.txt").write_text("x", encoding="utf-8")
    (skill_dir / "alias.txt").symlink_to(skill_dir / "target.txt")

    content = skills.read_skill(skills.SkillRoots(path=root), "alpha")
    assert "alias.txt" in content


def test_a_huge_skill_md_is_capped(root: Path) -> None:
    skill_dir = root / "big"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "x" * (skills.SKILL_MD_MAX_CHARS + 10_000), encoding="utf-8"
    )
    content = skills.read_skill(skills.SkillRoots(path=root), "big")
    assert len(content) < skills.SKILL_MD_MAX_CHARS + 2_000


def test_the_file_listing_is_capped_and_says_so(root: Path) -> None:
    """A capped listing must not read as a complete one (review R2-8)."""
    skill_dir = _skill(root, "many")
    for n in range(skills.SKILL_MAX_FILES + 5):
        (skill_dir / f"f{n}.txt").touch()
    content = skills.read_skill(skills.SkillRoots(path=root), "many")
    assert f"{skills.SKILL_MAX_FILES}+ shown" in content
    assert "PARTIAL" in content
    assert "total" not in content, "a cut listing claimed to be the total"


def test_a_whole_file_listing_is_not_marked_partial(root: Path) -> None:
    skill_dir = _skill(root, "few")
    for n in range(3):
        (skill_dir / f"f{n}.txt").touch()
    content = skills.read_skill(skills.SkillRoots(path=root), "few")
    # Three files plus SKILL.md itself.
    assert "4 total" in content
    assert "PARTIAL" not in content


def test_a_truncated_skill_md_says_it_is_truncated(root: Path) -> None:
    """`SKILL.md` read at the budget used to look complete (review R2-8)."""
    skill_dir = _skill(root, "long")
    (skill_dir / "SKILL.md").write_text(
        "---\nname: long\ndescription: d\n---\n" + "x" * (skills.SKILL_MD_MAX_CHARS + 500),
        encoding="utf-8",
    )
    content = skills.read_skill(skills.SkillRoots(path=root), "long")
    assert "PARTIAL" in content
    assert str(skills.SKILL_MD_MAX_CHARS) in content


def test_a_skill_md_of_exactly_the_limit_is_not_called_partial(root: Path) -> None:
    """The margin is what makes "at the limit" and "longer" distinguishable."""
    skill_dir = _skill(root, "exact")
    body = "x" * (skills.SKILL_MD_MAX_CHARS - 10)
    (skill_dir / "SKILL.md").write_text(body, encoding="utf-8")
    content = skills.read_skill(skills.SkillRoots(path=root), "exact")
    assert "SKILL.md" in content


def test_a_long_directory_listing_says_it_stopped(root: Path) -> None:
    """The listing budget is applied while scanning, and reported (review R2-7)."""
    for n in range(skills.SKILL_MAX_FILES + 5):
        _skill(root, f"s{n}")
    listing = skills.list_skills(skills.SkillRoots(path=root))
    assert "PARTIAL" in listing
    assert str(skills.SKILL_MAX_FILES) in listing


def test_a_short_directory_listing_is_not_partial(root: Path) -> None:
    for n in range(3):
        _skill(root, f"t{n}")
    assert "PARTIAL" not in skills.list_skills(skills.SkillRoots(path=root))


# -- front matter ------------------------------------------------------------


def test_front_matter_is_parsed() -> None:
    name, description = skills.parse_skill_frontmatter(
        "---\nname: alpha\ndescription: does things\n---\nbody", "fallback"
    )
    assert (name, description) == ("alpha", "does things")


def test_quotes_are_stripped() -> None:
    name, description = skills.parse_skill_frontmatter(
        "---\nname: \"alpha\"\ndescription: 'does things'\n---\n", "fallback"
    )
    assert (name, description) == ("alpha", "does things")


def test_a_file_without_front_matter_falls_back_to_its_directory_name() -> None:
    assert skills.parse_skill_frontmatter("just a body", "dirname") == ("dirname", "")


def test_an_unterminated_front_matter_is_ignored() -> None:
    assert skills.parse_skill_frontmatter("---\nname: alpha\nbody", "fallback") == (
        "fallback",
        "",
    )


def test_the_front_matter_may_follow_leading_whitespace() -> None:
    name, _ = skills.parse_skill_frontmatter("\n\n---\nname: alpha\n---\n", "fallback")
    assert name == "alpha"


# -- through the executor ----------------------------------------------------


def test_the_executor_delegates_to_this_module(root: Path) -> None:
    """The split kept the tool surface: same names, same results."""
    from chatgpt_use.adapters.tools.executor import ToolExecutor

    _skill(root, "alpha", "a skill")
    executor = ToolExecutor(
        cwd=root,
        permission_mode=PermissionMode.safe,
        auto_approve=True,
        skills=skills.SkillRoots(path=root),
    )
    assert "- alpha: a skill" in executor.execute("list_skills", {}).content
    assert "# skill: alpha" in executor.execute("read_skill", {"name": "alpha"}).content
