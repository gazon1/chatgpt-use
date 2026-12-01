"""Which Chrome profiles are signed in to ChatGPT.

`--profile auto` tries the relay first and then the Chrome profiles that hold
a live chatgpt.com session. The Rust reference detects them by reading
Chrome's Cookies SQLite DB — its own docstring says so: "The Python reference
reads the Cookies SQLite DB; we skip that here to avoid adding a sqlite3 dep".
`sqlite3` is in the standard library, so there is nothing to add.

Only the cookie NAMES are read. The values are encrypted by Chrome and are
not needed: the presence of a chatgpt.com session cookie is the evidence that
the profile is signed in, and the names are not a secret.

The detection is best-effort, exactly as the Rust reference's is: a profile
whose database cannot be read is skipped, and a browser that is not installed
is not an error — the relay still works without it.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

__all__ = ["CHATGPT_COOKIE_HOST", "chrome_roots", "detect_logged_in_profiles"]

#: The host whose cookies say a profile is signed in to ChatGPT.
CHATGPT_COOKIE_HOST = "chatgpt.com"

#: The cookie names ChatGPT's session leaves behind. They are matched by
#: pattern rather than spelled out, because Chrome and the auth library both
#: rename them (`__Secure-next-auth.session-token`,
#: `__Host-next-auth.session-token`, `__Secure-authjs.session-token`, …) and
#: every one of them ends in `session-token`.
_SESSION_COOKIE_PATTERN = "%session-token%"


def chrome_roots() -> tuple[Path, ...]:
    """The Chrome user-data directories on this machine.

    They are where the profile databases live; a browser that is installed
    somewhere else simply is not found, and that is not an error.
    """
    home = Path.home()
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        return (
            Path(local) / "Google" / "Chrome" / "User Data",
            Path(local) / "Chromium" / "User Data",
        )
    if sys.platform == "darwin":
        return (
            home / "Library" / "Application Support" / "Google" / "Chrome",
            home / "Library" / "Application Support" / "Chromium",
        )
    return (
        home / ".config" / "google-chrome",
        home / ".config" / "google-chrome-beta",
        home / ".config" / "chromium",
    )


def detect_logged_in_profiles(roots: Sequence[Path] | None = None) -> list[str]:
    """The Chrome profiles that hold a chatgpt.com session cookie.

    The names are the profile directory names — `Default`, `Profile 1` — which
    is what `chrome-use --profile` takes. A profile that cannot be read is
    skipped: the detection is a best-effort extra, never a gate.
    """
    found: list[str] = []
    for root in roots if roots is not None else chrome_roots():
        for profile in _profiles_of(root):
            if profile.name not in found and _has_chatgpt_cookie(profile):
                found.append(profile.name)
    return found


def _profiles_of(root: Path) -> list[Path]:
    """The profile directories of one Chrome user-data root."""
    if not root.is_dir():
        return []
    profiles: list[Path] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        # A directory we may not read says nothing about the profiles.
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        if entry.name != "Default" and not entry.name.startswith("Profile "):
            continue
        if _cookie_db(entry) is not None:
            profiles.append(entry)
    return profiles


def _cookie_db(profile: Path) -> Path | None:
    """The cookie database of one profile, wherever Chrome keeps it."""
    for candidate in (profile / "Cookies", profile / "Network" / "Cookies"):
        if candidate.is_file():
            return candidate
    return None


def _has_chatgpt_cookie(profile: Path) -> bool:
    """Does this profile hold a chatgpt.com session cookie?"""
    db = _cookie_db(profile)
    if db is None:
        return False
    with tempfile.TemporaryDirectory(prefix="cgu-cookies-") as tmp:
        copy = Path(tmp) / "Cookies"
        try:
            shutil.copyfile(db, copy)
        except OSError:
            return False
        # The write-ahead log holds the freshest cookies — without it a
        # just-signed-in profile looks signed out.
        for suffix in ("-wal", "-shm"):
            side = db.with_name(db.name + suffix)
            if not side.is_file():
                continue
            with contextlib.suppress(OSError):
                shutil.copyfile(side, copy.with_name(copy.name + suffix))
        try:
            with contextlib.closing(sqlite3.connect(f"file:{copy}?mode=ro", uri=True)) as conn:
                rows = conn.execute(
                    "SELECT name FROM cookies WHERE host_key LIKE ? AND name LIKE ?",
                    (f"%{CHATGPT_COOKIE_HOST}", _SESSION_COOKIE_PATTERN),
                ).fetchall()
        except sqlite3.Error:
            # A database that is not a cookie database (or not readable at
            # all) says nothing about this profile.
            return False
    return bool(rows)
