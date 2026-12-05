"""The registry of registered OAuth clients is bounded (review finding, round 9).

The registration endpoint is reachable without the shared secret: anyone who
can reach the server can ask it to remember a client. The registry used to
grow without end, so the endpoint was a way to make the server use more and
more memory. It is bounded now: at most `max_registered_clients` clients are
held at a time, a registration that arrives when the registry is full is
refused, and a registration nobody comes back to expires.

`docs/contract/contract.json` -> `oauth.registration_limits` is the arbiter.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import anyio
import httpx
import pytest
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from chatgpt_use.adapters.mcp import oauth as oauth_module
from chatgpt_use.adapters.mcp import remote
from chatgpt_use.adapters.mcp.oauth import (
    CLIENT_IDLE_TTL,
    MAX_REGISTERED_CLIENTS,
    McpOAuthProvider,
    OAuthServer,
)
from chatgpt_use.adapters.tools.catalog import catalog_for_profile
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
LIMITS = CONTRACT["oauth"]["registration_limits"]

REDIRECT_URI = "https://client.example.com/callback"
PASSWORD = "the-shared-secret"


class _Clock:
    """The provider's clock, so an idle expiry can be waited out."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def time(self) -> float:
        return self.now


def _a_client(client_id: str = "the-client") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        client_secret="the-secret",
        redirect_uris=[AnyUrl(REDIRECT_URI)],
    )


def _catalog(tmp_path: Path) -> remote.ToolCatalog:
    return remote.ToolCatalog(
        specs=tuple(catalog_for_profile("read-only")),
        executor=ToolExecutor(cwd=tmp_path, permission_mode=PermissionMode.safe, auto_approve=True),
        read_only=True,
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )


def _client(app: Any) -> httpx.AsyncClient:
    """A client that speaks to the app in this process."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cast(Any, app)),
        base_url="http://localhost:8788",
    )


def test_the_limits_are_the_contract_limits() -> None:
    """The bounds the code uses are the bounds the contract fixes."""
    assert LIMITS["max_registered_clients"] == MAX_REGISTERED_CLIENTS
    assert LIMITS["client_idle_ttl_secs"] == CLIENT_IDLE_TTL


def test_the_registry_holds_at_most_the_contract_limit() -> None:
    """The registry does not grow past the limit."""
    provider = McpOAuthProvider(max_clients=2)

    async def fill() -> None:
        await provider.register_client(_a_client("one"))
        await provider.register_client(_a_client("two"))

    anyio.run(fill)

    assert provider.has_room_for_a_client() is False
    with pytest.raises(RegistrationError):
        anyio.run(provider.register_client, _a_client("three"))


def test_a_registration_over_the_limit_is_refused(tmp_path: Path) -> None:
    """The endpoint answers the client that arrives when the registry is full."""
    oauth = OAuthServer(PASSWORD)
    app = remote.build_app(_catalog(tmp_path), oauth=oauth)

    async def fill() -> None:
        for index in range(MAX_REGISTERED_CLIENTS):
            await oauth.provider.register_client(_a_client(f"client-{index}"))

    anyio.run(fill)

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.post("/register", json={"redirect_uris": [REDIRECT_URI]})

    response = anyio.run(call)

    assert response.status_code == LIMITS["over_capacity"]["status"]
    assert response.json()["error"] == LIMITS["over_capacity"]["error"]


def test_an_unused_registration_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registration nobody comes back to lets its slot go."""
    clock = _Clock()
    monkeypatch.setattr(oauth_module, "time", clock)
    provider = McpOAuthProvider(client_ttl=100)

    anyio.run(provider.register_client, _a_client())
    clock.now += 101

    assert anyio.run(provider.get_client, "the-client") is None


def test_a_registration_that_is_used_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registration in use lives longer than the idle time."""
    clock = _Clock()
    monkeypatch.setattr(oauth_module, "time", clock)
    provider = McpOAuthProvider(client_ttl=100)
    anyio.run(provider.register_client, _a_client("used"))
    anyio.run(provider.register_client, _a_client("unused"))

    clock.now += 50
    assert anyio.run(provider.get_client, "used") is not None

    clock.now += 51
    assert anyio.run(provider.get_client, "unused") is None
    assert anyio.run(provider.get_client, "used") is not None
