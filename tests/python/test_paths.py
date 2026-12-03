"""`paths.home` follows the contract per platform, like the Rust implementation."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from chatgpt_use.infrastructure.paths import Paths, _home, _home_env

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
ENV_VARS = ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_unix_uses_home_and_ignores_userprofile(env: pytest.MonkeyPatch) -> None:
    env.setenv("HOME", "/home/dev")
    env.setenv("USERPROFILE", r"C:\Users\dev")
    assert _home_env(windows=False) == "/home/dev"


def test_windows_prefers_userprofile_over_home(env: pytest.MonkeyPatch) -> None:
    env.setenv("HOME", "/home/dev")
    env.setenv("USERPROFILE", r"C:\Users\dev")
    assert _home_env(windows=True) == r"C:\Users\dev"


def test_windows_falls_back_to_drive_and_path(env: pytest.MonkeyPatch) -> None:
    env.setenv("HOMEDRIVE", "C:")
    env.setenv("HOMEPATH", r"\Users\dev")
    assert _home_env(windows=True) == r"C:\Users\dev"


def test_without_any_home_the_current_directory_is_used(env: pytest.MonkeyPatch) -> None:
    assert _home_env(windows=True) is None
    assert _home() == Path.cwd()


def test_the_surface_lock_follows_home_on_every_platform(env: pytest.MonkeyPatch) -> None:
    env.setenv("HOME", "/home/dev")
    assert Paths(home=Path(r"C:\Users\dev")).surface_lock == Path("/home/dev/.chatgpt-web.lock")


def test_without_home_the_surface_lock_follows_the_home_directory(env: pytest.MonkeyPatch) -> None:
    assert Paths(home=Path("/home/dev")).surface_lock == Path("/home/dev/.chatgpt-web.lock")


def test_the_state_dir_follows_the_home_directory(env: pytest.MonkeyPatch) -> None:
    paths = Paths(home=Path("/home/dev"))
    assert paths.state_dir == Path("/home/dev/.chatgpt-use")
    assert paths.auth_file == Path("/home/dev/.chatgpt-use/auth.json")


def test_a_receipt_stays_inside_the_requests_directory() -> None:
    paths = Paths(home=Path("/home/dev"))
    assert paths.receipt("req-1") == Path("/home/dev/.chatgpt-use/requests/req-1.json")


@pytest.mark.parametrize("request_id", ["../escape", "..", "a/b", ".hidden", "", "a" * 129])
def test_an_invalid_request_id_never_becomes_a_path(request_id: str) -> None:
    paths = Paths(home=Path("/home/dev"))
    with pytest.raises(ValueError):
        paths.receipt(request_id)


@pytest.mark.parametrize(
    "name", ["../escape", "..", "a/b", ".hidden", "", "a" * 129, "CON", "nul", "COM1", "LPT1"]
)
def test_an_invalid_conversation_name_never_becomes_a_path(name: str) -> None:
    paths = Paths(home=Path("/home/dev"))
    with pytest.raises(ValueError):
        paths.conversation(name)


def test_the_home_directory_comes_from_the_environment(env: pytest.MonkeyPatch) -> None:
    env.setenv("HOME", "/home/dev")
    env.setenv("USERPROFILE", r"C:\Users\dev")
    expected = r"C:\Users\dev" if os.name == "nt" else "/home/dev"
    assert Paths.from_environment().home == Path(expected)


def test_every_contract_path_is_the_path_the_tool_uses(env: pytest.MonkeyPatch) -> None:
    """The paths of the contract are the paths the code builds."""
    env.setenv("HOME", "/home/dev")
    env.delenv("XDG_CACHE_HOME", raising=False)
    contract = CONTRACT["paths"]
    paths = Paths(home=Path("/home/dev"))

    def under_home(template: str) -> str:
        return template.replace("~", "/home/dev")

    assert str(paths.state_dir) == under_home(contract["state_dir"])
    assert str(paths.auth_file) == under_home(contract["auth"])
    assert str(paths.projects_file) == under_home(contract["projects"])
    assert str(paths.ledger_file) == under_home(contract["ledger"])
    assert str(paths.throttle_file) == under_home(contract["throttle"])
    assert str(paths.surface_lock) == under_home(contract["surface_lock"])
    assert str(paths.receipt("req-1")) == under_home(contract["receipts"]).replace("<id>", "req-1")
    assert str(paths.conversation("review")) == under_home(contract["conversations"]).replace(
        "<name>", "review"
    )
    assert str(paths.update_check_cache) == under_home(
        contract["update_check_cache"].replace("${XDG_CACHE_HOME:-~/.cache}", "~/.cache")
    )
