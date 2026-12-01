"""The browser adapter: the `chrome-use` subprocess and the surface around it.

It holds the process lifecycle (issue #2), the page probes, the conversation
identity and the turn state machine (issue #15). Every browser process call
in this project goes through `chrome_use.py` and nowhere else.
"""

from .chrome_use import (
    BIN_CANDIDATES,
    BIN_SUFFIXES,
    ChromeUse,
    build_argv,
    decode_eval_output,
    find_binary,
    pick_binary,
    profile_candidates,
)
from .conversation import (
    RATE_LIMIT_MSG,
    WEB_CONVO_URL,
    WEB_NEW_CHAT_URL,
    WEB_PROJECT_URL,
    Connected,
    Conversation,
    connect,
)
from .page import ChromeUsePage, Page
from .session import BrowserOpener, BrowserSession
from .turn import INSERT_CHUNK_CHARS, POLL_INTERVAL, SERVER_CHECK_EVERY, TurnRunner

__all__ = [
    "BIN_CANDIDATES",
    "BIN_SUFFIXES",
    "INSERT_CHUNK_CHARS",
    "POLL_INTERVAL",
    "RATE_LIMIT_MSG",
    "SERVER_CHECK_EVERY",
    "WEB_CONVO_URL",
    "WEB_NEW_CHAT_URL",
    "WEB_PROJECT_URL",
    "BrowserOpener",
    "BrowserSession",
    "ChromeUse",
    "ChromeUsePage",
    "Connected",
    "Conversation",
    "Page",
    "TurnRunner",
    "build_argv",
    "connect",
    "decode_eval_output",
    "find_binary",
    "pick_binary",
    "profile_candidates",
]
