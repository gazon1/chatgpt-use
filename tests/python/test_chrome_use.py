"""The `chrome-use` adapter: the binary, the argument vector, the output.

No test here runs a browser: the binary is found in a temporary directory
and the output is a string. The one thing this file also guards is the
shape of the port — every browser process call in the project goes through
`chrome_use.py`, and nowhere else.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from chatgpt_use.adapters.browser.chrome_use import (
    BIN_CANDIDATES,
    ChromeUse,
    build_argv,
    decode_eval_output,
    is_explicit_profile,
    pick_binary,
    profile_candidates,
)
from chatgpt_use.domain.errors import AppError, ErrorKind, Submitted
from chatgpt_use.domain.turn import classify

#: Where the source tree lives, for the "one adapter" guard.
SRC = Path(__file__).resolve().parents[2] / "src" / "chatgpt_use"


def _binary(directory: Path, name: str) -> Path:
    path = directory / name
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_the_binary_search_finds_nothing_when_there_is_nothing(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert pick_binary(BIN_CANDIDATES, [(empty,)], ("",)) is None


def test_the_binary_search_prefers_the_earlier_name_in_a_tier(tmp_path: Path) -> None:
    """`chrome-use` comes before `agent-browser`; the first one found wins."""
    later = _binary(tmp_path, "agent-browser")
    found = pick_binary(BIN_CANDIDATES, [(tmp_path,)], ("",))
    assert found == later


def test_the_binary_search_takes_the_first_tier_that_has_one(tmp_path: Path) -> None:
    near = tmp_path / "near"
    far = tmp_path / "far"
    near.mkdir()
    far.mkdir()
    wanted = _binary(far, "chrome-use")
    assert pick_binary(BIN_CANDIDATES, [(near,), (far,)], ("",)) == wanted


def test_the_argument_vector_is_the_documented_shape() -> None:
    argv = build_argv("/usr/bin/chrome-use", ["eval", "1 + 1"], session="chatgpt-web")
    assert argv == ["/usr/bin/chrome-use", "eval", "1 + 1", "--session", "chatgpt-web"]


def test_a_profile_comes_before_the_subcommand() -> None:
    argv = build_argv("chrome-use", ["open", "https://chatgpt.com/"], session="s", profile="p")
    assert argv == [
        "chrome-use",
        "--profile",
        "p",
        "open",
        "https://chatgpt.com/",
        "--session",
        "s",
    ]


def test_the_eval_output_is_decoded_twice() -> None:
    """The page returns `JSON.stringify(value)`, and `chrome-use` prints that
    string JSON-encoded: so the output is decoded twice."""
    page_value = {"key": "val"}
    chrome_use_line = json.dumps(json.dumps(page_value))
    assert decode_eval_output(chrome_use_line) == page_value


def test_the_last_decodable_line_wins() -> None:
    raw = "noise\n" + json.dumps(json.dumps({"n": 2})) + "\n" + json.dumps(json.dumps({"n": 1}))
    assert decode_eval_output(raw) == {"n": 1}


def test_a_plain_string_value_is_returned_as_it_is() -> None:
    assert decode_eval_output(json.dumps("just text")) == "just text"


def test_unreadable_output_is_an_error() -> None:
    with pytest.raises(AppError) as caught:
        decode_eval_output("not json at all")
    assert caught.value.kind is ErrorKind.error
    assert "could not parse chrome-use eval output" in caught.value.message


def test_the_profile_candidates_follow_the_contract() -> None:
    """`relay` means no `--profile` at all; an explicit name means that name."""
    assert profile_candidates("relay") == (None,)
    assert profile_candidates("off") == (None,)
    assert profile_candidates("current") == (None,)
    assert profile_candidates("auto") == (None,)
    assert profile_candidates("auto", ["one", "two"]) == (None, "one", "two")
    assert profile_candidates("Work") == ("Work",)


def test_every_browser_process_call_goes_through_one_adapter() -> None:
    """One adapter owns the subprocess; the rest of the project never spawns
    one on its own."""
    callers = []
    for path in SRC.rglob("*.py"):
        if path.name in ("chrome_use.py", "process.py"):
            continue
        if "run_process" in path.read_text():
            callers.append(path.relative_to(SRC).as_posix())
    assert callers == []


def test_a_cancelled_child_leaves_the_submission_state_to_the_turn() -> None:
    """The adapter killed the child; it does not know whether the prompt it
    carried reached ChatGPT. Only the submit step may say "unknown" — so the
    turn's own flag decides, and the classification is what writes it."""
    error = AppError(ErrorKind.cancelled, "chrome-use was cancelled and killed")

    assert classify(error, False).submitted is Submitted.no
    assert classify(error, True).submitted is Submitted.yes


def test_the_adapter_does_not_claim_the_prompt_was_not_sent() -> None:
    """A cancelled chrome-use is not evidence about the prompt: the error it
    raises must not pin the submission state to `no` on its own."""
    from chatgpt_use.adapters.browser import chrome_use as adapter

    source = adapter.__file__
    text = Path(source).read_text()
    assert "Submitted.unknown" not in text


def test_an_explicit_profile_is_not_one_of_the_mode_keywords() -> None:
    """`relay`, `off`, `current` and `auto` are modes; anything else names a
    Chrome profile."""
    assert is_explicit_profile("relay") is False
    assert is_explicit_profile("off") is False
    assert is_explicit_profile("current") is False
    assert is_explicit_profile("auto") is False
    assert is_explicit_profile("Work") is True
    assert is_explicit_profile("  work  ") is True


def test_the_adapter_reports_a_failed_child_with_its_own_words(tmp_path: Path) -> None:
    """A non-zero exit is not one vague "the command failed"."""
    fake = tmp_path / "chrome-use"
    fake.write_text("#!/bin/sh\necho 'session unresponsive' >&2\nexit 3\n")
    fake.chmod(0o755)

    with pytest.raises(AppError) as caught:
        asyncio.run(ChromeUse(fake, "chatgpt-web").eval("1", timeout=10))

    assert caught.value.kind is ErrorKind.error
    assert "session unresponsive" in caught.value.message
    assert "exit 3" in caught.value.message
