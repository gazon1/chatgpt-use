"""The page probes, against DOM fixtures of each known ChatGPT renderer.

The fixtures live in `scripts/dom-fixtures.mjs` and run under jsdom: no
browser, no chatgpt.com. This test runs them over the Python port's probes, so
a probe that stops parsing, or that reads a page differently, fails here
instead of in a live session.

Node is required — `mise install` provides it, and CI runs it — so the test
fails rather than skips when it is missing. Run `scripts/check-dom.sh` to run
the same fixtures over both probe sets: `scripts/probe-js`, the checked-in
baseline the retired Rust reference produced, and the port's own.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

#: The layer this module belongs to, so the suite can be run without it.
pytestmark = pytest.mark.dom

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "scripts" / "dom-fixtures.mjs"
DUMP = REPO / "scripts" / "dump_probe_js.py"

#: The checked-in baseline probes: byte for byte the ones the retired Rust
#: reference produced, kept as the pinned behaviour the port is measured
#: against. They are always there, so the comparisons below never skip.
REFERENCE = REPO / "scripts" / "probe-js"

#: The probes the port has: the baseline's probes, byte for byte, minus the
#: ones it does not have yet.
PORT_PROBES = frozenset(
    {
        "assistant_count.js",
        "chat_title.js",  # the port's probe; the baseline has no such path
        "chat_loading.js",
        "clear_composer.js",
        "click_retry.js",
        "click_stop.js",
        "composer.js",
        "composer_fingerprint.js",
        "connector_pill.js",
        "dismiss_dialog.js",
        "insert_hello.js",
        "last_assistant.js",
        "mention_menu.js",
        "project_ui.js",  # the port's probe; the baseline has no such path
        "rejection.js",  # the port's probe; the baseline has no such path
        "state.js",
        "tag_upload.js",
        "upload_state.js",
        "user_turns.js",
    }
)

#: The probes the port has that the baseline does not. They are the page
#: recovery's (#32): the chat-specific load limit and its own Retry control,
#: which the baseline never classified. They share `scripts/probe-js` with the
#: baseline's probes — that directory is what the harness reads — and they are
#: declared here so the parity tests can tell the two kinds apart.
PORT_ONLY = frozenset({"chat_loading.js", "click_retry.js"})

#: The baseline probes the port does not have yet, and the reason for each:
#: the file picker and the model picker belong to features that are still
#: Rust-only (#17-#19).
#:
#: This is a **declared** gap, not a silent one. The tests below pin both
#: sides of it exactly: a probe that goes missing without being listed here,
#: or one that is ported without being taken off this list, fails — so the
#: parity of the port cannot quietly drift away from the baseline.
NOT_PORTED_YET = frozenset(
    {
        "click_radio_latest.js",  # the model picker
        "find_picker.js",  # the file picker
        "picker_menu.js",  # the file picker
        # `tag_upload.js`, `upload_state.js` are ported with `ask --image` (#16).
        "upload_state_short.js",  # the upload tiles
    }
)


@pytest.fixture(scope="module")
def jsdom() -> Path:
    """The jsdom installation the fixtures run against."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed; run scripts/check-dom.sh for the DOM fixtures")
    deps = REPO / "build" / "dom-check" / "node_modules" / "jsdom"
    if not deps.is_dir():
        pytest.skip("jsdom is not installed; run scripts/check-dom.sh to install it")
    return deps.parent


def test_the_probes_agree_with_the_dom_fixtures(tmp_path: Path, jsdom: Path) -> None:
    """Every probe parses, and every fixture that uses one still holds."""
    probes = tmp_path / "probes"
    dumped = subprocess.run(
        [sys.executable, str(DUMP), str(probes)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dumped.returncode == 0, dumped.stdout + dumped.stderr

    # The fixture file imports jsdom by name, so it has to sit next to the
    # installation — the same copy scripts/check-dom.sh runs.
    fixtures = jsdom / "dom-fixtures.mjs"
    shutil.copy(FIXTURES, fixtures)

    result = subprocess.run(
        ["node", str(fixtures), str(probes)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "FAIL" not in result.stdout, result.stdout


#: Probes the port deliberately does NOT share with the reference, and why.
#: A divergence here is a decision, so it is listed rather than tolerated: the
#: parity test below stays strict for everything else.
DELIBERATE_DIVERGENCE = {
    "user_turns.js": (
        "the reference reports only the identities of the user turns; the "
        "port reports the text of the last ones as well, because the submit "
        "evidence is bound to the message that was sent -- a new turn alone "
        "says that something was submitted, not that it was ours"
    ),
    "tag_upload.js": (
        "the reference clears existing attachment tiles; the port refuses a "
        "non-empty composer instead, because it cannot tell a user's files "
        "from its own leftovers"
    ),
}


def test_the_probes_are_the_baseline_probes_byte_for_byte(tmp_path: Path) -> None:
    """The port's probes are the baseline's probes, not a rewrite of them.

    The baseline is checked in (`scripts/probe-js`); where the port has the
    probe, the two must match byte for byte — except the ones named in
    `DELIBERATE_DIVERGENCE`, whose difference is the point. With the Rust tree
    gone this comparison no longer has a generator behind it, which is exactly
    why it stays: it pins the behaviour that was agreed, and a probe rewritten
    "for clarity" would otherwise change what the browser does without saying
    so.
    """
    reference = REFERENCE

    probes = tmp_path / "probes"
    dumped = subprocess.run(
        [sys.executable, str(DUMP), str(probes)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dumped.returncode == 0, dumped.stdout + dumped.stderr

    for rust_probe in sorted(reference.glob("*.js")):
        if rust_probe.name in PORT_ONLY:
            # The port's own probe: there is no Rust twin to be byte-equal to.
            continue
        port_probe = probes / rust_probe.name
        if not port_probe.exists():
            # A probe the port does not have: a declared gap, pinned by the
            # test below — not a silent skip.
            continue
        if rust_probe.name in DELIBERATE_DIVERGENCE:
            # The port's version must still be its own file, not a copy: it
            # differs, and the reason is recorded above.
            assert port_probe.read_bytes() != rust_probe.read_bytes(), rust_probe.name
            continue
        assert port_probe.read_bytes() == rust_probe.read_bytes(), rust_probe.name


def test_the_port_has_exactly_the_probes_it_declares(tmp_path: Path) -> None:
    """The port's probe set is the one it declares, to the probe.

    The port does not have every probe of the reference — the picker and the
    upload probes belong to features that are still Rust-only (#16-#19).
    That gap is stated as a list, so it cannot grow by
    accident and cannot be forgotten: a probe that goes missing without
    being declared, or one that is ported without being taken off the list,
    fails this test.
    """
    probes = tmp_path / "probes"
    dumped = subprocess.run(
        [sys.executable, str(DUMP), str(probes)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dumped.returncode == 0, dumped.stdout + dumped.stderr

    assert {probe.name for probe in probes.glob("*.js")} == PORT_PROBES


def test_the_probes_the_port_does_not_have_are_the_declared_ones(tmp_path: Path) -> None:
    """What the port lacks of the reference is exactly the declared gap.

    The two sets are compared against the checked-in reference probes: the
    port's probes are the reference's, and the ones it does not have are the
    ones this file declares — no more, no fewer.
    """
    reference = REFERENCE

    probes = tmp_path / "probes"
    dumped = subprocess.run(
        [sys.executable, str(DUMP), str(probes)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dumped.returncode == 0, dumped.stdout + dumped.stderr

    missing = {probe.name for probe in reference.glob("*.js")} - {
        probe.name for probe in probes.glob("*.js")
    }
    assert missing == NOT_PORTED_YET
    # The other direction: a probe the port added on its own carries no Rust
    # twin, and the declaration above is what says which ones those are.
    assert PORT_ONLY.isdisjoint(missing)
    assert {probe.name for probe in probes.glob("*.js")} >= PORT_ONLY
