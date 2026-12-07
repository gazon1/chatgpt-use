"""The claim on the right to create a project.

The right is taken before the create control is handed to the browser, so
two runs cannot both press it. The claim outlives the run that took it --
so it has to be written where the next run finds it, and a claim that
cannot be read has to be said so rather than read as "nothing happened".
"""

from __future__ import annotations

import json
import threading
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

    assert state.claim("chatgpt-use") is not None, "the run did not get the right to create"

    assert paths.projects_file.exists(), "the claim did not reach the file"
    again = ProjectState(paths)
    note = again.pending("chatgpt-use")
    assert note is not None
    assert note.name == "chatgpt-use"
    assert note.at > 0, "the claim does not say when the creation happened"
    assert note.token, "the claim does not say which run took it"


def test_the_right_to_create_a_name_is_taken_only_once(paths: Paths) -> None:
    """Two runs cannot both press the create control of one name.

    The check and the write happen together under the lock, so the second
    run is told that somebody else holds the right -- and it does not
    create anything.
    """
    first = ProjectState(paths)
    second = ProjectState(paths)

    assert first.claim("chatgpt-use") is not None
    assert second.claim("chatgpt-use") is None, "two runs took the right to create"


def test_a_claim_of_another_name_is_not_this_claim(paths: Paths) -> None:
    state = ProjectState(paths)
    state.claim("chatgpt-use")

    assert state.pending("other-project") is None
    assert state.claim("other-project") is not None, "the claim of another name was refused"


def test_a_claim_is_given_back(paths: Paths) -> None:
    state = ProjectState(paths)
    token = state.claim("chatgpt-use")
    assert token is not None

    assert state.release("chatgpt-use", token) is True

    assert state.pending("chatgpt-use") is None
    assert ProjectState(paths).pending("chatgpt-use") is None
    assert state.claim("chatgpt-use") is not None, "the right was not given back"


def test_a_claim_of_one_name_does_not_take_another_one(paths: Paths) -> None:
    state = ProjectState(paths)
    token = state.claim("chatgpt-use")
    other = state.claim("other-project")
    assert token is not None and other is not None

    state.release("chatgpt-use", token)

    assert state.pending("chatgpt-use") is None
    assert state.pending("other-project") is not None


def test_a_creation_the_page_showed_is_remembered_with_its_id(paths: Paths) -> None:
    """A confirmed creation is a project that exists -- and it says so.

    The claim goes and the creation comes in ONE write: a run that finds
    neither would take the right and make a second project of a name the
    page already showed.
    """
    state = ProjectState(paths)
    state.claim("chatgpt-use")

    state.confirm("chatgpt-use", "gizmo-2")

    assert state.pending("chatgpt-use") is None, "the claim was not given back"
    made = state.created("chatgpt-use")
    assert made is not None, "the creation was not remembered"
    assert made.project_id == "gizmo-2", made.project_id
    assert made.at > 0, "the creation does not say when it happened"
    assert ProjectState(paths).created("chatgpt-use") is not None, "the note did not reach the file"


def test_a_name_that_was_created_may_not_be_created_again(paths: Paths) -> None:
    """The project exists: nobody may make a second one of that name."""
    state = ProjectState(paths)
    state.confirm("chatgpt-use", "gizmo-2")

    assert state.claim("chatgpt-use") is None, "a second project of that name may be created"


def test_a_release_touches_the_claim_and_not_the_creation(paths: Paths) -> None:
    """Giving a claim back does not touch the creation of the name."""
    state = ProjectState(paths)
    token = state.claim("chatgpt-use")
    assert token is not None
    state.confirm("chatgpt-use", "gizmo-2")

    assert state.release("chatgpt-use", token) is False, "the claim was settled already"

    assert state.created("chatgpt-use") is not None, "the creation was forgotten by a release"


def test_a_forget_touches_the_creation_and_not_the_claim(paths: Paths) -> None:
    state = ProjectState(paths)
    state.claim("chatgpt-use")
    state.confirm("chatgpt-use", "gizmo-2")
    state.claim("other-project")

    state.forget("chatgpt-use")

    assert state.created("chatgpt-use") is None, "the creation was not forgotten"
    assert state.pending("other-project") is not None, "a claim of another name was taken away"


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
        {"name": "chatgpt-use", "at": 1700000000.0},
        {"name": "chatgpt-use", "at": 1700000000.0, "token": ""},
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


@pytest.mark.parametrize(
    "at",
    [
        float("nan"),
        float("inf"),
        float("-inf"),
        1e300,
        -1e300,
    ],
)
def test_a_time_that_no_calendar_could_hold_is_not_a_time(paths: Paths, at: float) -> None:
    """A time that is not a time is a state this tool cannot trust.

    The JSON of a broken file can hold a NaN or an Infinity, and a number
    that large is an infinity once it is a float. Such a value is not a
    moment the tool can put in words, and reading it must not fall over
    with an exception of its own -- and it must not be read as the
    absence of a creation either.
    """
    _write(
        paths,
        {"pending": {"chatgpt-use": {"name": "chatgpt-use", "at": at, "token": "abc"}}},
    )

    with pytest.raises(ProjectStateError):
        ProjectState(paths).pending("chatgpt-use")

    with pytest.raises(ProjectStateError):
        ProjectState(paths).claim("chatgpt-use")


def test_a_claim_without_a_state_directory_lives_in_the_process_only() -> None:
    state = ProjectState()

    token = state.claim("chatgpt-use")
    assert token is not None
    assert state.pending("chatgpt-use") is not None
    assert state.claim("chatgpt-use") is None, "the right was taken twice"
    state.release("chatgpt-use", token)
    assert state.pending("chatgpt-use") is None


def test_a_run_that_does_not_hold_the_claim_cannot_give_it_back(paths: Paths) -> None:
    """A claim of another run is that run's right.

    The claim says which run took it, and only that run may give it back:
    a run that did not take it may not drop the protection it gives.
    """
    state = ProjectState(paths)
    token = state.claim("chatgpt-use")
    assert token is not None

    other = ProjectState(paths)

    assert other.release("chatgpt-use", "a-token-of-another-run") is False
    assert other.release("chatgpt-use", "") is False
    assert ProjectState(paths).pending("chatgpt-use") is not None, "the claim was taken away"


def test_an_old_token_cannot_drop_the_claim_of_a_newer_run(paths: Paths) -> None:
    """A token of a claim that is gone cannot touch the claim that took its place."""
    state = ProjectState(paths)
    old = state.claim("chatgpt-use")
    assert old is not None
    state.release("chatgpt-use", old)
    new = state.claim("chatgpt-use")
    assert new is not None and new != old

    assert state.release("chatgpt-use", old) is False
    assert ProjectState(paths).pending("chatgpt-use") is not None, "the newer claim was dropped"


def test_a_run_that_sees_the_project_settles_the_claim_of_another_run(paths: Paths) -> None:
    """The page settles the name for everybody.

    The claim may be the claim of another run: that run pressed the create
    control and the page showed the project. The claim becomes the
    confirmed creation -- and a third run may not take the right to create
    a second project of that name.
    """
    first = ProjectState(paths)
    assert first.claim("chatgpt-use") is not None

    second = ProjectState(paths)
    second.confirm("chatgpt-use", "gizmo-2")

    note = ProjectState(paths).lookup_state("chatgpt-use")
    assert note.pending is None, "the claim of the other run was not settled"
    assert note.created is not None, "the creation was not written down"
    assert note.created.project_id == "gizmo-2"
    assert ProjectState(paths).claim("chatgpt-use") is None, "a second project may be created"


def test_the_creation_of_a_name_is_not_dropped_by_another_run_that_sees_it(paths: Paths) -> None:
    """One page that shows the project does not free the name.

    The list of another tab may still show what it showed before the
    creation, and a run whose list is behind must not make a second
    project of that name. So the creation stays written down.
    """
    state = ProjectState(paths)
    state.confirm("chatgpt-use", "gizmo-2")

    other = ProjectState(paths)
    other.confirm("chatgpt-use", "gizmo-2")

    note = ProjectState(paths).lookup_state("chatgpt-use")
    assert note.created is not None, "the creation was forgotten by a run that saw it"
    assert note.created.project_id == "gizmo-2"
    assert ProjectState(paths).claim("chatgpt-use") is None


def test_the_claim_and_the_creation_are_read_together(paths: Paths) -> None:
    """The state of a name is one thing, not two reads that may disagree."""
    state = ProjectState(paths)
    token = state.claim("chatgpt-use")
    assert token is not None

    note = state.lookup_state("chatgpt-use")

    assert note.pending is not None
    assert note.pending.token == token
    assert note.created is None


def test_only_one_of_many_runs_takes_the_right(paths: Paths) -> None:
    """The claim is taken under the lock: one right, many runs.

    The check and the write happen together, so the runs that lose do not
    press the create control -- and the file holds exactly one claim, with
    the token of the run that won it.
    """
    tokens: list[str] = []

    def take() -> None:
        token = ProjectState(paths).claim("chatgpt-use")
        if token is not None:
            tokens.append(token)

    threads = [threading.Thread(target=take) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(tokens) == 1, "more than one run took the right to create"
    note = ProjectState(paths).lookup_state("chatgpt-use")
    assert note.pending is not None
    assert note.pending.token == tokens[0]
