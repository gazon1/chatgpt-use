#!/usr/bin/env python3
"""Dump the page probes of the Python port into a directory of `.js` files.

`scripts/check-dom.sh` runs two probe sets against the same DOM fixtures of
each known ChatGPT renderer: the checked-in baseline (`scripts/probe-js`, the
probes the retired Rust reference produced) and this port's. A divergence
between them shows up as a failing fixture rather than as a surprise in
production.

Usage: python scripts/dump_probe_js.py [build/probe-js-py]
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from chatgpt_use.adapters.browser.conversation_title import js_chat_title
from chatgpt_use.adapters.browser.page import (
    JS_ASSISTANT_COUNT,
    JS_CHAT_LOADING,
    JS_CLEAR_COMPOSER,
    JS_CLICK_RETRY,
    JS_CLICK_STOP,
    JS_COMPOSER,
    JS_COMPOSER_FINGERPRINT,
    JS_DISMISS_DIALOG,
    JS_LAST_ASSISTANT,
    JS_REJECTION,
    JS_STATE,
    JS_TAG_UPLOAD,
    JS_USER_TURNS,
    js_connector_pill,
    js_insert_text,
    js_mention_menu,
    js_upload_state,
)
from chatgpt_use.adapters.browser.project_ui import js_project_ui

#: The probe name the DOM fixtures use -> the Python probe behind it.
#: The names are the Rust ones, so one fixture file serves both sets.
PROBES: dict[str, str] = {
    "state": JS_STATE,
    "user_turns": JS_USER_TURNS,
    "assistant_count": JS_ASSISTANT_COUNT,
    "last_assistant": JS_LAST_ASSISTANT,
    "composer": JS_COMPOSER,
    "dismiss_dialog": JS_DISMISS_DIALOG,
    "click_stop": JS_CLICK_STOP,
    "clear_composer": JS_CLEAR_COMPOSER,
    "composer_fingerprint": JS_COMPOSER_FINGERPRINT,
    "insert_hello": js_insert_text("hello"),
    # Not in the Rust reference: the probes the page recovery of #32 reads.
    "chat_loading": JS_CHAT_LOADING,
    "click_retry": JS_CLICK_RETRY,
    "tag_upload": JS_TAG_UPLOAD,
    "upload_state": js_upload_state(["login-failed.png"]),
    "rejection": JS_REJECTION,
    # The connector flow: the `@`-mention menu, and the pill it leaves.
    "mention_menu": js_mention_menu("chatgpt-use"),
    "connector_pill": js_connector_pill("chatgpt-use"),
    # The Project operations (issue #70): the page's own list of projects,
    # its new-project dialog and the chat menu that files a conversation
    # into a project. One probe, several steps.
    "project_ui": js_project_ui("lookup", "chatgpt-use"),
    # The visible chat title (issue #71): the conversation's own menu, its
    # rename entry, the name field and the read-back. One probe, several
    # steps.
    "chat_title": js_chat_title("set", "#3373", "11111111-2222-3333-4444-555555555555"),
}


def main() -> int:
    """Write every probe into the given directory."""
    target = Path(sys.argv[1] if len(sys.argv) > 1 else "build/probe-js-py")
    target.mkdir(parents=True, exist_ok=True)
    for name, js in PROBES.items():
        (target / f"{name}.js").write_text(js, encoding="utf-8")
    print(f"wrote {len(PROBES)} probes to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
