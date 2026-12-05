"""The runtime defaults of the contract.

`contract.json` records two defaults per flag: the one the parser declares
(`default`) and the one that really applies when the flag is omitted
(`effective_default`). Where they disagree, the effective one is what a port
has to reproduce. These are those values.
"""

from __future__ import annotations

from .enums import BusyPolicy

__all__ = [
    "CONNECTORS_SETTINGS_URL",
    "DEFAULT_BUSY",
    "DEFAULT_CONNECTOR",
    "DEFAULT_HOST",
    "DEFAULT_PROFILE",
    "DEFAULT_PROJECT",
    "DEFAULT_SESSION",
    "DEFAULT_TIMEOUT",
    "MCP_BASH_TIMEOUT",
    "MCP_PORT",
    "REVIEW_BASE",
    "REVIEW_MAX_STEPS",
    "RUN_MAX_STEPS",
    "SERVE_PORT",
    "WORK_MAX_TURNS",
    "WORK_MODEL",
    "WORK_RETRIES",
    "WORK_TIMEOUT_FLOOR",
]

#: The Chrome profile the commands drive unless they are told otherwise.
DEFAULT_PROFILE = "auto"

#: The ChatGPT project a conversation is filed under.
DEFAULT_PROJECT = "chatgpt-use"

#: The wall-clock budget per model turn, in seconds.
DEFAULT_TIMEOUT = 300

#: What happens when the ChatGPT window is busy.
DEFAULT_BUSY = BusyPolicy.wait

#: Every command that drives the ChatGPT window shares ONE chrome-use session.
DEFAULT_SESSION = "chatgpt-web"

#: `work` needs minutes per turn: building and testing take minutes.
WORK_TIMEOUT_FLOOR = 1200

#: `work` talks to the connector, which cannot use a Pro model.
WORK_MODEL = "instant"

#: `refresh` opens the Connectors settings page unless it is told otherwise.
CONNECTORS_SETTINGS_URL = "https://chatgpt.com/#settings/Connectors"

#: The host the local servers bind to.
DEFAULT_HOST = "127.0.0.1"

#: The connector the commands @-mention into a message.
DEFAULT_CONNECTOR = "chatgpt-use"

#: `run` stops after this many agent-loop iterations.
RUN_MAX_STEPS = 40

#: `review` compares against this ref unless it is told otherwise.
REVIEW_BASE = "main"

#: `review` stops after this many tool rounds.
REVIEW_MAX_STEPS = 20

#: The port of the Anthropic-compatible endpoint.
SERVE_PORT = 8787

#: The port of the local MCP server.
MCP_PORT = 8788

#: The per-command timeout of the persistent `bash` terminal.
MCP_BASH_TIMEOUT = 300

#: The default of `work --retries`, which is DEPRECATED and ignored.
#:
#: The flag used to re-nudge ChatGPT when its report looked thin. That re-send
#: was removed (#62: a thin summary does not prove the tools did not run), so
#: the value now controls nothing. It is kept so the flag still parses and
#: `--help` still shows it, and the contract says it is deprecated.
WORK_RETRIES = 1

#: `work` stops after this many turns when `--loop` is set.
WORK_MAX_TURNS = 8
