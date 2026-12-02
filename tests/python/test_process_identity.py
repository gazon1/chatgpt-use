"""What is known about the process a receipt names (PR #48 review, round eleven).

"Does the pid exist?" and "may this pid be signalled?" are two questions,
and one answer for both is how a cancel ends up signalling a stranger that
inherited the pid. `psutil` reads the process table; these tests put a fake
process in its place, so they say what they mean on every platform.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

import psutil
import pytest

from chatgpt_use.domain.models import OwnerState
from chatgpt_use.infrastructure import process as process_module
from chatgpt_use.infrastructure.process import owner_state


class FakeProcess:
    """One entry of the process table: a status, a command line, a name."""

    def __init__(
        self,
        *,
        status: str = psutil.STATUS_RUNNING,
        cmdline: Sequence[str] = ("chatgpt-use", "ask"),
        name: str = "chatgpt-use",
        denied: bool = False,
    ) -> None:
        self._status = status
        self._cmdline = list(cmdline)
        self._name = name
        self._denied = denied

    def status(self) -> str:
        return self._status

    def cmdline(self) -> list[str]:
        if self._denied:
            raise psutil.AccessDenied(pid=1)
        return list(self._cmdline)

    def name(self) -> str:
        return self._name


def given(monkeypatch: pytest.MonkeyPatch, process: FakeProcess | None) -> None:
    """Put `process` in the process table under every pid."""
    import psutil

    def lookup(_pid: int) -> FakeProcess:
        if process is None:
            raise psutil.NoSuchProcess(1)
        return process

    monkeypatch.setattr(process_module, "_lookup", lookup)


def test_a_pid_nobody_has_is_a_finished_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing runs under that pid: the owner does not hold the request."""
    given(monkeypatch, None)
    assert owner_state(4242) is OwnerState.finished


def test_no_pid_at_all_is_a_finished_owner() -> None:
    assert owner_state(0) is OwnerState.finished
    assert owner_state(-1) is OwnerState.finished


def test_our_own_running_process_is_an_alive_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    given(monkeypatch, FakeProcess())
    assert owner_state(4242) is OwnerState.alive


def test_our_own_pid_is_an_alive_owner_however_we_were_launched() -> None:
    """Our own pid is ours, whatever the command line says.

    The command line depends on how the process was started: an absolute path
    carries our name, a relative one (`python -m pytest`, `./chatgpt-use`)
    does not. A receipt that names our pid is ours all the same, or a resume
    would find the request free while we are still working on it.
    """
    assert owner_state(os.getpid()) is OwnerState.alive


def test_our_own_pid_is_an_alive_owner_even_under_another_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The process table may say something else; our pid is still ours."""
    given(monkeypatch, FakeProcess(cmdline=("python", "-m", "pytest"), name="python"))
    assert owner_state(os.getpid()) is OwnerState.alive


def test_a_zombie_is_not_an_owner_that_holds_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A zombie is in the process table and does nothing.

    Signalling it changes nothing and waiting for it never ends, so it must
    not be counted as a live owner (PR #48 review, round eleven, finding 4).
    """
    given(monkeypatch, FakeProcess(status=psutil.STATUS_ZOMBIE, cmdline=()))
    assert owner_state(4242) is OwnerState.finished


def test_a_pid_that_belongs_to_another_program_is_a_finished_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pid of a finished owner, reused by a stranger: the owner is gone."""
    given(monkeypatch, FakeProcess(cmdline=("firefox",), name="firefox"))
    assert owner_state(4242) is OwnerState.finished


def test_a_process_that_cannot_be_read_is_an_unknown_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It runs, and we may not look at it: neither ours to signal, nor gone."""
    given(monkeypatch, FakeProcess(denied=True))
    assert owner_state(4242) is OwnerState.unknown


def test_an_unknown_owner_still_holds_the_request() -> None:
    """Nobody may take a request somebody else may still be working on."""
    from chatgpt_use.domain.models import owner_holds

    assert owner_holds(OwnerState.alive)
    assert owner_holds(OwnerState.unknown)
    assert not owner_holds(OwnerState.finished)


def test_the_store_reports_the_owner_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The store's answer is the same one the process table gives."""
    from chatgpt_use.infrastructure.paths import Paths
    from chatgpt_use.infrastructure.receipts import ReceiptStore

    given(monkeypatch, FakeProcess())
    store = ReceiptStore(Paths(home=tmp_path))
    assert store.owner(4242) is OwnerState.alive
