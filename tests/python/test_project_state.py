"""The note that says a project creation may have happened.

A run that presses the Create control of the new-project dialog may never
learn what came of it. The note is what keeps the next run from creating a
second project with the same name -- so it has to outlive the run that
left it, and a note that cannot be read has to be said so.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from chatgpt_use.domain.models import ProjectStateError
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.projects import ProjectState


@pytest.fixture()
def paths(tmp_path: Path) -> Paths:
    return Paths(home=tmp_path)


def test_a_note_is_kept_where_the_next_run_will_find_it(paths: Paths) -> None:
    state = ProjectState(paths)

    state.mark("chatgpt-use")

    assert paths.projects_file.exists(), "the note did not reach the file"
    again = ProjectState(paths)
    note = again.pending("chatgpt-use")
    assert note is not None
    assert note.name == "chatgpt-use"
    assert note.at > 0, "the note does not say when the creation happened"


def test_a_note_of_another_name_is_not_this_note(paths: Paths) -> None:
    state = ProjectState(paths)
    state.mark("chatgpt-use")

    assert state.pending("other-project") is None


def test_a_settled_creation_is_forgotten(paths: Paths) -> None:
    state = ProjectState(paths)
    state.mark("chatgpt-use")

    state.clear("chatgpt-use")

    assert state.pending("chatgpt-use") is None
    assert ProjectState(paths).pending("chatgpt-use") is None


def test_a_note_of_one_name_does_not_take_another_one(paths: Paths) -> None:
    state = ProjectState(paths)
    state.mark("chatgpt-use")
    state.mark("other-project")

    state.clear("chatgpt-use")

    assert state.pending("chatgpt-use") is None
    assert state.pending("other-project") is not None


def test_a_note_that_cannot_be_read_is_not_a_note_that_says_nothing(paths: Paths) -> None:
    """A state this tool cannot trust is said, not read as "nothing happened"."""
    paths.projects_file.parent.mkdir(parents=True, exist_ok=True)
    paths.projects_file.write_text("{not json", encoding="utf-8")

    with pytest.raises(ProjectStateError):
        ProjectState(paths).pending("chatgpt-use")


def test_a_note_that_is_not_a_mapping_is_not_a_note(paths: Paths) -> None:
    paths.projects_file.parent.mkdir(parents=True, exist_ok=True)
    paths.projects_file.write_text(json.dumps([1, 2, 3]), encoding="utf-8")

    with pytest.raises(ProjectStateError):
        ProjectState(paths).pending("chatgpt-use")


def test_a_note_without_a_state_directory_lives_in_the_process_only() -> None:
    state = ProjectState()

    state.mark("chatgpt-use")

    assert state.pending("chatgpt-use") is not None
    state.clear("chatgpt-use")
    assert state.pending("chatgpt-use") is None
