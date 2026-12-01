"""Which Chrome profiles hold a ChatGPT session (the `--profile auto` fix).

The detection reads Chrome's Cookies SQLite DB — the standard library's
`sqlite3`, no new dependency — and only the cookie NAMES: the values are
encrypted by Chrome and are not needed. The presence of a chatgpt.com
session cookie is the evidence that a profile is signed in.

The detection is best-effort: a profile whose database cannot be read is
skipped, and a browser that is not installed is not an error. The relay
still works without it.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from chatgpt_use.adapters.browser.profiles import (
    chrome_roots,
    detect_logged_in_profiles,
)

_COOKIE_TABLE = """
CREATE TABLE cookies (
    creation_utc INTEGER NOT NULL,
    host_key TEXT NOT NULL,
    top_frame_site_key TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    encrypted_value BLOB NOT NULL,
    path TEXT NOT NULL,
    expires_utc INTEGER NOT NULL,
    is_secure INTEGER NOT NULL,
    is_httponly INTEGER NOT NULL,
    last_access_utc INTEGER NOT NULL,
    has_expires INTEGER NOT NULL,
    is_persistent INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    samesite INTEGER NOT NULL,
    source_scheme INTEGER NOT NULL,
    source_port INTEGER NOT NULL,
    has_cross_site_ancestor INTEGER NOT NULL
)
"""


def _profile(root: Path, name: str, cookies: list[tuple[str, str]]) -> Path:
    """One Chrome profile directory with a cookie database."""
    profile = root / name
    (profile / "Network").mkdir(parents=True)
    db = profile / "Network" / "Cookies"
    with sqlite3.connect(db) as conn:
        conn.execute(_COOKIE_TABLE)
        conn.executemany(
            "INSERT INTO cookies (creation_utc, host_key, top_frame_site_key, name, "
            "value, encrypted_value, path, expires_utc, is_secure, is_httponly, "
            "last_access_utc, has_expires, is_persistent, priority, samesite, "
            "source_scheme, source_port, has_cross_site_ancestor) "
            "VALUES (0, ?, '', ?, '', X'', '/', 0, 1, 1, 0, 1, 1, 1, 0, 0, 0, 0)",
            cookies,
        )
    return profile


def test_a_profile_with_a_chatgpt_session_cookie_is_found(tmp_path: Path) -> None:
    """The signed-in profile is detected, and named the way `--profile` wants."""
    _profile(
        tmp_path,
        "Default",
        [(".chatgpt.com", "__Secure-next-auth.session-token")],
    )

    assert detect_logged_in_profiles([tmp_path]) == ["Default"]


def test_a_profile_without_a_chatgpt_cookie_is_not_found(tmp_path: Path) -> None:
    """A browser that is signed out of ChatGPT is not a candidate."""
    _profile(tmp_path, "Default", [(".example.com", "session-token")])

    assert detect_logged_in_profiles([tmp_path]) == []


def test_every_signed_in_profile_is_found(tmp_path: Path) -> None:
    """Chrome has more than one profile, and the signed-in one may not be the
    first."""
    _profile(tmp_path, "Default", [(".example.com", "session-token")])
    _profile(
        tmp_path,
        "Profile 1",
        [(".chatgpt.com", "__Host-next-auth.session-token")],
    )

    assert detect_logged_in_profiles([tmp_path]) == ["Profile 1"]


def test_a_missing_browser_is_not_an_error(tmp_path: Path) -> None:
    """No Chrome at all: nothing to detect, and no failure."""
    assert detect_logged_in_profiles([tmp_path / "nowhere"]) == []


def test_an_unreadable_cookie_database_is_skipped(tmp_path: Path) -> None:
    """A database that is not a cookie database says nothing about the
    profile — it is skipped, not fatal."""
    profile = tmp_path / "Default"
    profile.mkdir()
    (profile / "Cookies").write_bytes(b"this is not a database")

    assert detect_logged_in_profiles([tmp_path]) == []


def test_the_chrome_roots_are_where_chrome_keeps_its_profiles() -> None:
    """The roots are per-platform, and every one of them is a directory the
    browser may or may not have created."""
    roots = chrome_roots()

    assert roots
    assert all(root.is_absolute() for root in roots)
    assert any("chrome" in root.name.lower() or "chromium" in root.name.lower() for root in roots)
