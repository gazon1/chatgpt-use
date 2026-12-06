"""The account cooldown and the pacing warnings (issue #16).

chatgpt.com throttles the ACCOUNT by request count, and `AGENTS.md` says the
account is the user's own. So the policy is decided offline, over plain
values, and the only state is a file in a temporary directory.

Nothing here opens a browser or spends quota.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.infrastructure.filelock import file_lock
from chatgpt_use.infrastructure.ledger import Ledger, count_recent
from chatgpt_use.infrastructure.throttle import (
    COOLDOWNS,
    DEFAULT_WARN_LOADS,
    EVENT_PAGE_LOAD,
    EVENT_SEND,
    REPEAT_WINDOW,
    Cooldown,
    Throttle,
    after_hit,
    human,
    pace_warning,
    remaining,
)

# ---------------------------------------------------------------------------
# The pure rules
# ---------------------------------------------------------------------------


def test_a_first_hit_cools_down_for_the_first_step() -> None:
    assert after_hit(None, 1000) == Cooldown(until=1000 + COOLDOWNS[0], last_hit=1000, hits=1)


def test_repeat_hits_within_the_hour_escalate_and_then_cap() -> None:
    state = after_hit(None, 0)
    for hits, step in ((2, COOLDOWNS[1]), (3, COOLDOWNS[2]), (4, COOLDOWNS[2])):
        state = after_hit(state, hits * 600)
        assert state.hits == hits
        assert state.until == hits * 600 + step


def test_a_hit_after_a_quiet_hour_starts_over() -> None:
    tired = Cooldown(until=1800, last_hit=0, hits=3)
    assert after_hit(tired, REPEAT_WINDOW).hits == 1


def test_a_hit_never_shortens_a_running_cooldown() -> None:
    """The account may still be cooling down from a longer, earlier hit."""
    long_running = Cooldown(until=20_000, last_hit=0, hits=1)
    assert after_hit(long_running, REPEAT_WINDOW + 1).until == 20_000


def test_remaining_is_none_once_the_cooldown_is_over() -> None:
    state = Cooldown(until=500, last_hit=200, hits=1)
    assert remaining(state, 400) == 100
    assert remaining(state, 500) is None
    assert remaining(None, 0) is None


def test_human_says_minutes_once_it_is_a_minute() -> None:
    assert human(59) == "59s"
    assert human(60) == "1 min"
    assert human(90) == "2 min"


def test_the_pace_warning_fires_at_its_limit_and_zero_disables_it() -> None:
    assert pace_warning(EVENT_PAGE_LOAD, DEFAULT_WARN_LOADS - 1, DEFAULT_WARN_LOADS) is None
    shown = pace_warning(EVENT_PAGE_LOAD, DEFAULT_WARN_LOADS, DEFAULT_WARN_LOADS)
    assert shown is not None and "page loads" in shown
    sent = pace_warning(EVENT_SEND, 40, 40)
    assert sent is not None and "prompts sent" in sent
    assert pace_warning(EVENT_SEND, 99, 0) is None


# ---------------------------------------------------------------------------
# The file, across processes
# ---------------------------------------------------------------------------


@pytest.fixture()
def throttle(tmp_path: Path) -> Throttle:
    return Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")


def test_a_hit_persists_so_the_next_run_sees_it(throttle: Throttle, monkeypatch) -> None:
    """The cooldown is account-wide and survives the run that recorded it."""
    throttle.note_hit(1000)
    assert throttle.load() == Cooldown(until=1000 + COOLDOWNS[0], last_hit=1000, hits=1)
    assert throttle.left(1000) == COOLDOWNS[0]
    assert throttle.left(1000 + COOLDOWNS[0]) is None


def test_the_cooldown_can_be_overridden_for_one_run(throttle: Throttle, monkeypatch) -> None:
    """`CHATGPT_USE_IGNORE_COOLDOWN` is documented environment, so it wins."""
    throttle.note_hit(1000)
    monkeypatch.setenv("CHATGPT_USE_IGNORE_COOLDOWN", "1")
    assert throttle.left(1000) is None


def test_the_refusal_says_how_long_and_how_to_go_anyway(throttle: Throttle) -> None:
    from chatgpt_use.infrastructure.receipts import now_secs

    throttle.note_hit(now_secs())
    refusal = throttle.refuse_message()
    assert refusal is not None
    assert "CHATGPT_USE_IGNORE_COOLDOWN=1" in refusal


def test_no_cooldown_means_no_refusal(throttle: Throttle) -> None:
    assert throttle.refuse_message() is None


def test_an_unreadable_cooldown_file_is_not_a_clear_one(throttle: Throttle) -> None:
    """A damaged file is damage, not permission (#48/4)."""
    throttle.path.write_text("not json", encoding="utf-8")
    assert throttle.load() is None, "there is no state to record a new hit from"
    assert throttle.refuse_message() is not None, "and new runs are refused"


# ---------------------------------------------------------------------------
# The ledger the pacing counts
# ---------------------------------------------------------------------------


def test_the_ledger_appends_one_json_line_per_event(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.jsonl")
    ledger.record("ask", {"prompt_chars": 3})
    ledger.record("handoff", {"to": "codex", "executed": False})
    lines = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = __import__("json").loads(lines[0])
    assert first["v"] == 1
    assert first["kind"] == "ask"
    assert first["data"]["prompt_chars"] == 3


def test_a_ledger_that_cannot_be_written_only_warns(tmp_path: Path) -> None:
    """A ledger error never fails the task it describes."""
    ledger = Ledger(tmp_path / "nested" / "ledger.jsonl")
    ledger.record("ask", {})  # the parent is created, so this succeeds
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory", encoding="utf-8")
    Ledger(blocker / "ledger.jsonl").record("ask", {})  # warns, does not raise


def test_the_pace_counts_only_events_of_that_kind_in_the_window() -> None:
    lines = [
        '{"v":1,"ts":100,"kind":"page_load","data":{}}',
        '{"v":1,"ts":4000,"kind":"page_load","data":{}}',
        '{"v":1,"ts":4100,"kind":"send","data":{}}',
        '{"v":1,"ts":4200,"kind":"page_load","data":{}}',
        'a torn first line from a mid-file seek, "kind":"page_load"',
    ]
    assert count_recent(lines, EVENT_PAGE_LOAD, 4300, 3600) == 2
    assert count_recent(lines, EVENT_SEND, 4300, 3600) == 1


def test_a_page_load_is_warned_and_recorded(throttle: Throttle, monkeypatch) -> None:
    monkeypatch.setenv("CHATGPT_USE_WARN_LOADS_PER_HOUR", "1")
    throttle.page_load()
    lines = throttle.ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert __import__("json").loads(lines[0])["kind"] == EVENT_PAGE_LOAD


def test_a_rate_limit_hit_starts_the_cooldown(throttle: Throttle) -> None:
    throttle.rate_limited()
    assert throttle.load() is not None


# ---------------------------------------------------------------------------
# PR #48 review, finding 9: concurrent hits must not be lost
# ---------------------------------------------------------------------------

#: A hitter: it records one rate-limit hit at a fixed instant.
HITTER = r"""
import sys
from pathlib import Path
from chatgpt_use.infrastructure.throttle import Throttle

state = Path(sys.argv[1])
Throttle(state / "throttle.json", state / "ledger.jsonl").note_hit(1000)
"""


@pytest.mark.os
def test_a_hit_waits_for_the_cooldowns_lock(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """#48/9: the read-modify-write is one critical section, and this proves it.

    A timing-based race test does not reproduce the bug reliably — the window
    is microseconds — so this checks the property that prevents it: while
    another holder has the cooldown's lock, `note_hit` cannot complete. Without
    the lock the write lands immediately and the assertion fails.
    """
    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    script = tmp_path / "hitter.py"
    script.write_text(HITTER)

    with file_lock(throttle.path):
        hitter = child(
            [sys.executable, str(script), str(tmp_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            # While WE hold the lock, the child cannot record its hit.
            with pytest.raises(subprocess.TimeoutExpired):
                hitter.wait(timeout=2)
        finally:
            pass

    hitter.wait(timeout=30)
    assert hitter.returncode == 0
    assert throttle.load() is not None, "the hit lands once the lock is free"


@pytest.mark.os
def test_concurrent_hits_are_all_counted(
    tmp_path: Path, child: Callable[..., subprocess.Popen[Any]]
) -> None:
    """#48/9: N simultaneous hits leave N recorded, not fewer."""
    import json

    script = tmp_path / "hitter.py"
    script.write_text(HITTER)
    children = [
        child(
            [sys.executable, str(script), str(tmp_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        for _ in range(6)
    ]
    for process in children:
        process.wait(timeout=60)

    state = json.loads((tmp_path / "throttle.json").read_text(encoding="utf-8"))
    assert state["hits"] == 6, f"every hit must be counted, got {state}"


def test_a_damaged_cooldown_refuses_instead_of_allowing(tmp_path: Path) -> None:
    """#48/4: a damaged file is not "no cooldown".

    Opening the browser is ~45 requests, which is what deepens a throttle, so
    an unreadable cooldown has to block rather than quietly permit.
    """
    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    for body in (
        b"{not json",
        b"[]",
        b'{"until": "abc"}',
        b'{"until": 1, "hits": null}',
        b"\xff\xfe",
    ):
        throttle.path.write_bytes(body)
        state, unreadable = throttle.read()
        assert state is None and unreadable, body
        refusal = throttle.refuse_message()
        assert refusal is not None, body
        assert "unreadable" in refusal, body


def test_a_missing_cooldown_is_not_a_damaged_one(tmp_path: Path) -> None:
    """The distinction the fix rests on: no file means no cooldown."""
    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    assert throttle.read() == (None, False)
    assert throttle.refuse_message() is None


def test_the_override_still_wins_over_a_damaged_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A documented escape hatch is a decision, so it is honoured."""
    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    throttle.path.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("CHATGPT_USE_IGNORE_COOLDOWN", "1")
    assert throttle.refuse_message() is None


def test_a_negative_cooldown_field_is_damage(tmp_path: Path) -> None:
    """#48/4: an impossible value means the file cannot be trusted."""
    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    throttle.path.write_text('{"until": -5, "last_hit": -1, "hits": 2}', encoding="utf-8")
    state, unreadable = throttle.read()
    assert state is None and unreadable


def test_an_absent_field_is_an_old_file_not_damage(tmp_path: Path) -> None:
    """A cooldown written before a field existed is still a cooldown."""
    throttle = Throttle(tmp_path / "throttle.json", tmp_path / "ledger.jsonl")
    throttle.path.write_text('{"until": 9999999999}', encoding="utf-8")
    state, unreadable = throttle.read()
    assert not unreadable
    assert state == Cooldown(until=9999999999, last_hit=0, hits=0)
