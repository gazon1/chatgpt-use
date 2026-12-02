"""The durable write the receipts and the cooldown share (issue #49).

A cooldown that is lost to a crash is the expensive failure: the account is
still resting, and the next run opens a page load exactly when it must not.
A receipt that is lost is worse still, because it is the evidence that a
prompt may have gone out. So both files are written the same way — temp file,
`fsync`, rename, `fsync` of the directory — and this checks that they really
are, rather than that the helper exists.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from chatgpt_use.domain.errors import Submitted
from chatgpt_use.domain.models import Receipt, ReceiptState
from chatgpt_use.infrastructure.atomic import write_atomic
from chatgpt_use.infrastructure.paths import Paths
from chatgpt_use.infrastructure.receipts import ReceiptStore
from chatgpt_use.infrastructure.throttle import Throttle


@pytest.fixture()
def synced(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Record every fd the code under test fsyncs."""
    calls: list[int] = []
    real = os.fsync

    def spy(fd: int) -> None:
        calls.append(fd)
        real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    return calls


def test_the_cooldown_is_written_with_an_fsync(tmp_path: Path, synced: list[int]) -> None:
    """The cooldown used to be written with `write_text` and no fsync at all."""
    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    throttle.note_hit(1000)
    assert synced, "the cooldown was written without an fsync"
    assert throttle.load() is not None
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == [], (
        "a temp file was left behind"
    )


def test_a_receipt_is_written_with_an_fsync(tmp_path: Path, synced: list[int]) -> None:
    store = ReceiptStore(Paths(tmp_path))
    store._save(_receipt("r1"))
    assert synced, "the receipt was written without an fsync"


def test_the_directory_of_a_rename_is_synced_too(tmp_path: Path, synced: list[int]) -> None:
    """A rename is a change to the directory, so the directory is synced."""
    write_atomic(tmp_path / "state.json", "{}")
    assert len(synced) >= 2, "the file was synced but its directory was not"


def test_a_failed_write_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(src: str, dst: str) -> None:
        raise OSError("rename failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        write_atomic(tmp_path / "state.json", "{}")
    assert list(tmp_path.iterdir()) == []


def test_the_receipt_on_disk_is_complete_json(tmp_path: Path) -> None:
    """A reader never sees half a receipt: the rename is the atomic step."""
    store = ReceiptStore(Paths(tmp_path))
    store._save(_receipt("r1"))
    payload = json.loads(store.path("r1").read_text(encoding="utf-8"))
    assert payload["request_id"] == "r1"


def _receipt(request_id: str) -> Receipt:
    return Receipt(
        request_id=request_id,
        state=ReceiptState.accepted,
        submitted=Submitted.no,
        pid=os.getpid(),
        created_at=1000,
        updated_at=1000,
    )
