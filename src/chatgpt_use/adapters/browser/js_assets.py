"""The page's JavaScript: the files, and the placeholders they carry.

The probes are the Rust reference's JavaScript, byte for byte — a reformatted
probe is a different probe. So they are not strings in a Python module: they
are files under `js/`, and this module renders them.

Rendering is a substitution, nothing more:

- the shared blocks a probe includes (`turn_helpers.js`, `composer_helper.js`,
  `token_prelude.js`) are substituted into their placeholders;
- a probe that is parameterised — a conversation id, a project id, a name, the
  text to type — carries a placeholder where the value goes, and the value is
  a JSON string, which is JavaScript's literal syntax.

The Rust reference writes those values with `serde_json`, which leaves
non-ASCII characters as they are, so `json_value` does too.
"""

from __future__ import annotations

import json
import re
from functools import cache
from importlib.resources import files

__all__ = ["json_value", "render"]

#: The shared blocks a probe includes, by their placeholder.
_INCLUDES = {
    "__CGU_RETRY_PANEL__": "retry_panel.js",
    "__CGU_TURN_HELPERS__": "turn_helpers.js",
    "__CGU_COMPOSER_HELPER__": "composer_helper.js",
    "__CGU_DOM_HELPERS__": "dom_helpers.js",
    "__CGU_TOKEN_PRELUDE__": "token_prelude.js",
}

#: The placeholder of a value a probe is parameterised with.
_PLACEHOLDER = re.compile(r"__CGU_[A-Z0-9_]+__")


@cache
def _read(name: str) -> str:
    """The text of one JS file of the package."""
    return (files(__package__) / "js" / name).read_text(encoding="utf-8")


def render(name: str, **values: str) -> str:
    """Render the probe `name`, with `values` filling its placeholders.

    A placeholder with no value is a broken probe, not an empty string: the
    probe would silently run without its block.
    """

    blocks = {token: _read(block) for token, block in _INCLUDES.items()}
    blocks.update(values)

    def substitute(match: re.Match[str]) -> str:
        token = match.group(0)
        if token not in blocks:
            raise KeyError(f"{name}: no value for the placeholder {token}")
        return blocks[token]

    return _PLACEHOLDER.sub(substitute, _read(name))


def json_value(value: str) -> str:
    """A string as a JavaScript literal."""
    return json.dumps(value, ensure_ascii=False)
