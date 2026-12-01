"""The page's JavaScript: the files, and the placeholders they carry.

The probes are files now, not strings in a Python module. These tests are
about that arrangement: a probe must render completely (no placeholder left
over), a missing value must be an error (not an empty probe), and no file may
be left in the directory unreferenced (an orphan probe is a probe nobody
runs).
"""

from __future__ import annotations

import inspect
import re
from importlib.resources import files

import pytest

from chatgpt_use.adapters.browser import js_assets, page


#: Every probe the module exposes, rendered with the values it takes.
def _rendered() -> dict[str, str]:
    """The rendered text of every probe of the module."""
    probes = {
        name: getattr(page, name)
        for name in dir(page)
        if name.startswith("JS_") and isinstance(getattr(page, name), str)
    }
    probes["js_project_ready"] = page.js_project_ready("gizmo-1")
    probes["js_open_and_refresh"] = page.js_open_and_refresh("Connector")
    probes["js_insert_text"] = page.js_insert_text("hello")
    probes["js_open_convo_in_place"] = page.js_open_convo_in_place("convo-1")
    probes["js_open_project_in_place"] = page.js_open_project_in_place("gizmo-1")
    probes["js_server_final"] = page.js_server_final("convo-1")
    probes["js_file_into_project"] = page.js_file_into_project("convo-1", "gizmo-1")
    probes["js_ensure_project"] = page.js_ensure_project("Project")
    return probes


def test_no_probe_keeps_a_placeholder() -> None:
    """Every probe renders completely — no `__CGU_…__` survives."""
    for name, rendered in _rendered().items():
        assert "__CGU_" not in rendered, name


def test_a_missing_value_is_an_error() -> None:
    """A probe whose value is missing raises, instead of running without it."""
    with pytest.raises(KeyError):
        js_assets.render("insert_text.js")


def test_every_js_file_is_reachable() -> None:
    """No file in `js/` is an orphan: each one is rendered by the module."""
    rendered_by = set(re.findall(r'render\(\s*"([^"]+)"', inspect.getsource(page)))
    rendered_by |= set(js_assets._INCLUDES.values())
    on_disk = {path.name for path in (files(js_assets.__package__) / "js").iterdir()}
    assert on_disk == rendered_by
