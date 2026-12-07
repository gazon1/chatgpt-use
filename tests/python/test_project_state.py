"""The claim on the right to create a project.

The right is taken before the create control is handed to the browser, so
two runs cannot both press it. The claim outlives the run that took it --
so it has to be written where the next run finds it, and a claim that
cannot be read has to be said so rather than read as "nothing happened".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.domain.models import ProjectStateError
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.projects import ProjectState


@pytest.fixture()
def paths(tmp_path: Path) -> Paths:
    return Paths(home=tmp_path)


def test_a_claim_is_kept_where_the_next_run_will_find_it(paths: Paths) -> None:
    state = ProjectState(paths)

    assert state.claim("chatgpt-use") is True, "the run did not get the right to create"

    assert paths.projects_file.exists(), "the claim did not reach the file"
    again = ProjectState(paths)
    note = again.pending("chatgpt-use")
    assert note is not None
    assert note.name == "chatgpt-use"
    assert note.at > 0, "the claim does not say when the creation happened"


def test_the_right_to_create_a_name_is_taken_only_once(paths: Paths) -> None:
    """Two runs cannot both press the create control of one name.

    The check and the write happen together under the lock, so the second
    run is told that somebody else holds the right -- and it does not
    create anything.
    """
    first = ProjectState(paths)
    second = ProjectState(paths)

    assert first.claim("chatgpt-use") is True
    assert second.claim("chatgpt-use") is False, "two runs took the right to create"


def test_a_claim_of_another_name_is_not_this_claim(paths: Paths) -> None:
    state = ProjectState(paths)
    state.claim("chatgpt-use")

    assert state.pending("other-project") is None
    assert state.claim("other-project") is True, "the claim of another name was refused"


def test_a_settled_creation_is_forgotten(paths: Paths) -> None:
    state = ProjectState(paths)
    state.claim("chatgpt-use")

    state.clear("chatgpt-use")

    assert state.pending("chatgpt-use") is None
    assert ProjectState(paths).pending("chatgpt-use") is None
    assert state.claim("chatgpt-use") is True, "the right was not given back"


def test_a_claim_of_one_name_does_not_take_another_one(paths: Paths) -> None:
    state = ProjectState(paths)
    state.claim("chatgpt-use")
    state.claim("other-project")

    state.clear("chatgpt-use")

    assert state.pending("chatgpt-use") is None
    assert state.pending("other-project") is not None


def test_a_claim_that_cannot_be_read_is_not_a_claim_that_says_nothing(paths: Paths) -> None:
    """A state this tool cannot trust is said, not read as "nothing happened"."""
    paths.projects_file.parent.mkdir(parents=True, exist_ok=True)
    paths.projects_file.write_text("{not json", encoding="utf-8")

    with pytest.raises(ProjectStateError):
        ProjectState(paths).pending("chatgpt-use")


def test_a_claim_that_is_not_a_mapping_is_not_a_claim(paths: Paths) -> None:
    paths.projects_file.parent.mkdir(parents=True, exist_ok=True)
    paths.projects_file.write_text(json.dumps([1, 2, 3]), encoding="utf-8")

    with pytest.raises(ProjectStateError):
        ProjectState(paths).pending("chatgpt-use")


def _write(paths: Paths, payload: dict[str, Any]) -> None:
    paths.projects_file.parent.mkdir(parents=True, exist_ok=True)
    paths.projects_file.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    "entry",
    [
        None,
        "chatgpt-use",
        [],
        {"name": "chatgpt-use"},
        {"at": 1700000000.0},
        {"name": "chatgpt-use", "at": "soon"},
        {"name": "other-project", "at": 1700000000.0},
    ],
)
def test_an_entry_that_does_not_say_what_it_claims_is_not_an_entry(
    paths: Paths, entry: Any
) -> None:
    """A broken entry is a broken state, not an absent one.

    The entry of a name says that a creation of that name may have
    happened. An entry that does not say that -- a null, a name that is
    not this one, a time that is not a time -- cannot be read as the
    absence of a creation: the run that cannot read it does not create.
    """
    _write(paths, {"pending": {"chatgpt-use": entry}})

    with pytest.raises(ProjectStateError):
        ProjectState(paths).pending("chatgpt-use")


def test_a_broken_entry_stops_the_creation_as_well(paths: Paths) -> None:
    _write(paths, {"pending": {"chatgpt-use": None}})

    with pytest.raises(ProjectStateError):
        ProjectState(paths).claim("chatgpt-use")


def test_a_claim_without_a_state_directory_lives_in_the_process_only() -> None:
    state = ProjectState()

    assert state.claim("chatgpt-use") is True
    assert state.pending("chatgpt-use") is not None
    assert state.claim("chatgpt-use") is False, "the right was taken twice"
    state.clear("chatgpt-use")
    assert state.pending("chatgpt-use") is None
