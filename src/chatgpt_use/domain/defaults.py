"""The runtime defaults of the contract.

`contract.json` records two defaults per flag: the one the parser declares
(`default`) and the one that really applies when the flag is omitted
(`effective_default`). Where they disagree, the effective one is what a port
has to reproduce. These are those values.
"""

from __future__ import annotations

__all__ = [
    "CONNECTORS_SETTINGS_URL",
    "DEFAULT_SESSION",
    "WORK_MODEL",
    "WORK_TIMEOUT_FLOOR",
]

#: Every command that drives the ChatGPT window shares ONE chrome-use session.
DEFAULT_SESSION = "chatgpt-web"

#: `work` needs minutes per turn: building and testing take minutes.
WORK_TIMEOUT_FLOOR = 1200

#: `work` talks to the connector, which cannot use a Pro model.
WORK_MODEL = "instant"

#: `refresh` opens the Connectors settings page unless it is told otherwise.
CONNECTORS_SETTINGS_URL = "https://chatgpt.com/#settings/Connectors"
