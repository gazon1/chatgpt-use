"""The OAuth mode of the remote MCP server (P11, issue #21 and #18).

`docs/contract/contract.json` → `oauth` is the arbiter: the discovery and
protected-resource documents, the dynamic registration, the authorization-code
flow with PKCE (S256), the token response — and the lifetimes.

The authorization server is the official MCP SDK's (`mcp.server.auth`): the
documents, the registration, the token endpoint and the PKCE check are the
SDK's. The authorization form in front of them is this project's own.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyHttpUrl
from starlette.types import ASGIApp

from chatgpt_use.adapters.mcp import remote
from chatgpt_use.adapters.mcp.oauth import (
    ACCESS_TOKEN_TTL,
    ALLOWED_HOSTS_ENV,
    AUTHORIZATION_CODE_TTL,
    PUBLIC_URL_ENV,
    REFRESH_TOKEN_TTL,
    TRUSTED_PROXIES_ENV,
    IssuerPolicy,
    McpOAuthProvider,
    OAuthServer,
    OAuthTokenVerifier,
    policy_from_env,
)
from chatgpt_use.adapters.tools.catalog import catalog_for_profile
from chatgpt_use.adapters.tools.executor import ToolExecutor
from chatgpt_use.domain.enums import PermissionMode

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = json.loads((ROOT / "docs" / "contract" / "contract.json").read_text(encoding="utf-8"))
OAUTH = CONTRACT["oauth"]
AUTH = CONTRACT["mcp"]["http_server"]["auth"]

#: The shared secret: in oauth mode it is the authorization password.
PASSWORD = "the-shared-secret"

#: Where the client sends the browser back to.
REDIRECT_URI = "https://client.example.com/callback"

#: The RFC 7636 test vector.
VERIFIER = OAUTH["pkce"]["example_verifier"]
CHALLENGE = OAUTH["pkce"]["example_challenge"]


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
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost:8788",
    )


async def _register(client: httpx.AsyncClient) -> dict[str, Any]:
    """The registered client: the SDK's own registration."""
    response = await client.post("/register", json={"redirect_uris": [REDIRECT_URI]})
    assert response.status_code == OAUTH["registration"]["status"]
    return dict(response.json())


def _params(client_id: str) -> dict[str, str]:
    """The authorization request of the contract's flow."""
    return {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "the-state",
    }


async def _authorize(
    client: httpx.AsyncClient,
    client_id: str,
    password: str = PASSWORD,
    resource: str | None = None,
) -> str:
    """The authorization code of one form submission."""
    data = {**_params(client_id), "password": password}
    if resource is not None:
        data["resource"] = resource
    response = await client.post("/authorize", data=data)
    assert response.status_code == 302, response.text
    return str(response.headers["location"]).split("code=")[1].split("&")[0]


async def _token(
    client: httpx.AsyncClient, registration: dict[str, Any], code: str
) -> dict[str, Any]:
    """The access token of one code."""
    response = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": VERIFIER,
            "redirect_uri": REDIRECT_URI,
            "client_id": registration["client_id"],
            "client_secret": registration["client_secret"],
        },
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


class _Host:
    """A loopback port serving one ASGI app for the duration of a test.

    The SDK's Streamable HTTP app has a lifespan, and the ASGI transport of
    the test client does not run one — so the app that answers the MCP route
    is served by a real server here.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.url = ""

    async def __aenter__(self) -> str:
        import uvicorn

        config = uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="error")
        self.server = uvicorn.Server(config)
        # A test has no terminal to handle signals on.
        self.server.install_signal_handlers = lambda: None  # ty: ignore[missing-attribute]
        self.group = anyio.create_task_group()
        await self.group.__aenter__()
        self.group.start_soon(self.server.serve)
        while not self.server.started:
            await anyio.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self.url

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.server.should_exit = True
        for _ in range(200):
            if not self.server.started:
                break
            await anyio.sleep(0.01)
        await self.group.__aexit__(exc_type, exc, tb)  # ty: ignore[invalid-argument-type]


def test_the_discovery_document_is_the_contract_document(tmp_path: Path) -> None:
    """The discovery document is the contract's, field for field."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.get("/.well-known/oauth-authorization-server")

    response = anyio.run(call)

    assert response.status_code == 200
    assert response.json() == OAUTH["discovery"]


def test_the_protected_resource_document_is_the_contract_document(tmp_path: Path) -> None:
    """The protected-resource document is the contract's."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.get("/.well-known/oauth-protected-resource")

    response = anyio.run(call)

    assert response.status_code == 200
    assert response.json() == OAUTH["protected_resource"]


def _discovery(app: Any, headers: dict[str, str]) -> httpx.Response:
    """The discovery document, as this client asks for it."""

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.get("/.well-known/oauth-authorization-server", headers=headers)

    return anyio.run(call)


def test_the_issuer_is_the_address_the_operator_configured(tmp_path: Path) -> None:
    """The canonical address wins, whatever the request claims."""
    policy = IssuerPolicy(
        public_url="https://mcp.example.com",
        allowed_hosts=frozenset({"mcp.example.com", "localhost"}),
    )
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD, policy=policy))

    response = _discovery(
        app,
        {
            "host": "localhost:8788",
            "x-forwarded-proto": "https",
            "x-forwarded-host": "evil.example.com",
        },
    )

    assert response.status_code == 200
    assert response.json()["issuer"] == "https://mcp.example.com"


def test_a_host_nobody_allowed_is_refused(tmp_path: Path) -> None:
    """A request that names a host this server is not is not answered."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    response = _discovery(app, {"host": "evil.example.com"})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_the_forwarded_headers_of_an_untrusted_client_are_ignored(tmp_path: Path) -> None:
    """A client's own forwarding headers publish nothing."""
    policy = IssuerPolicy(allowed_hosts=frozenset({"mcp.example.com", "localhost"}))
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD, policy=policy))

    response = _discovery(app, {"host": "mcp.example.com", "x-forwarded-proto": "https"})

    assert response.status_code == 200
    assert response.json()["issuer"] == "http://localhost:8788"


def test_a_trusted_proxy_publishes_the_address_it_forwards(tmp_path: Path) -> None:
    """The forwarding headers of a CONFIGURED proxy are believed."""
    policy = IssuerPolicy(
        allowed_hosts=frozenset({"mcp.example.com", "localhost"}),
        trusted_proxies=frozenset({"127.0.0.1"}),
    )
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD, policy=policy))

    response = _discovery(app, {"host": "mcp.example.com", "x-forwarded-proto": "https"})

    assert response.status_code == 200
    assert response.json()["issuer"] == "https://mcp.example.com"


def test_a_trusted_proxy_cannot_publish_a_host_nobody_allowed(tmp_path: Path) -> None:
    """Even a trusted proxy names only an allowed host."""
    policy = IssuerPolicy(
        allowed_hosts=frozenset({"localhost"}),
        trusted_proxies=frozenset({"127.0.0.1"}),
    )
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD, policy=policy))

    response = _discovery(
        app,
        {
            "host": "localhost:8788",
            "x-forwarded-proto": "https",
            "x-forwarded-host": "evil.example.com",
        },
    )

    assert response.status_code == 200
    assert response.json()["issuer"] == "http://localhost:8788"


def test_a_forwarded_host_with_a_userinfo_part_publishes_nothing(tmp_path: Path) -> None:
    """A userinfo part in the forwarded authority is not the name it claims.

    `mcp.example.com:443@attacker.example` names `attacker.example`: the
    name before the `@` is a userinfo, not a host. A trusted proxy must not
    be able to publish an address the allowlist never allowed.
    """
    policy = IssuerPolicy(
        allowed_hosts=frozenset({"mcp.example.com", "localhost"}),
        trusted_proxies=frozenset({"127.0.0.1"}),
    )
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD, policy=policy))

    response = _discovery(
        app,
        {
            "host": "localhost:8788",
            "x-forwarded-proto": "https",
            "x-forwarded-host": "mcp.example.com:443@attacker.example",
        },
    )

    assert response.status_code == 200
    assert response.json()["issuer"] == "http://localhost:8788"


def test_a_host_with_a_userinfo_part_is_refused(tmp_path: Path) -> None:
    """The `Host` header is an authority, and a userinfo is not a name."""
    policy = IssuerPolicy(allowed_hosts=frozenset({"mcp.example.com", "localhost"}))
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD, policy=policy))

    response = _discovery(app, {"host": "mcp.example.com:443@attacker.example"})

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"


def test_an_authority_is_a_name_and_a_port_and_nothing_else(tmp_path: Path) -> None:
    """Every branch of the parser, at its boundary."""
    policy = IssuerPolicy(allowed_hosts=frozenset({"mcp.example.com", "::1", "localhost"}))

    assert policy.allows("mcp.example.com")
    assert policy.allows("mcp.example.com:443")
    assert policy.allows("[::1]:8788")
    assert not policy.allows("")
    assert not policy.allows("mcp.example.com:443@attacker.example")
    assert not policy.allows("mcp.example.com:port")
    assert not policy.allows("mcp.example.com:999999")
    assert not policy.allows("mcp example.com")


def test_the_policy_is_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The operator configures the issuer with the environment."""
    monkeypatch.setenv(PUBLIC_URL_ENV, "https://mcp.example.com/")
    monkeypatch.setenv(ALLOWED_HOSTS_ENV, "mcp.example.com, other.example.com")
    monkeypatch.setenv(TRUSTED_PROXIES_ENV, "10.0.0.1")

    policy = policy_from_env(host="127.0.0.1", port=8788)

    assert policy.public_url == "https://mcp.example.com"
    assert policy.allows("mcp.example.com")
    assert policy.allows("other.example.com")
    assert policy.allows("localhost:8788")
    assert not policy.allows("evil.example.com")
    assert policy.trusted_proxies == frozenset({"10.0.0.1"})
    assert policy.local_origin == "http://localhost:8788"


def test_the_registration_is_the_contract_registration(tmp_path: Path) -> None:
    """A registered client gets the contract's registration."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.post("/register", json={"redirect_uris": [REDIRECT_URI]})

    response = anyio.run(call)

    assert response.status_code == OAUTH["registration"]["status"]
    registration = response.json()
    assert (
        registration["token_endpoint_auth_method"]
        == OAUTH["registration"]["token_endpoint_auth_method"]
    )
    assert registration["grant_types"] == OAUTH["registration"]["grant_types"]
    assert registration["response_types"] == OAUTH["registration"]["response_types"]
    assert registration["scope"] == OAUTH["registration"]["scope"]
    assert registration["client_id"]
    assert registration["client_secret"]


def test_the_rfc7636_vector_completes_the_flow(tmp_path: Path) -> None:
    """The contract's verifier and challenge are a pair the SDK accepts."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            return await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": VERIFIER,
                    "redirect_uri": REDIRECT_URI,
                    "client_id": registration["client_id"],
                    "client_secret": registration["client_secret"],
                },
            )

    response = anyio.run(call)

    assert response.status_code == 200


def test_the_authorization_code_becomes_an_access_token(tmp_path: Path) -> None:
    """The whole flow: a code, a token, and a bearer that passes."""
    oauth = OAuthServer(PASSWORD)
    app = remote.build_app(_catalog(tmp_path), oauth=oauth)

    async def call() -> dict[str, Any]:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            return await _token(client, registration, code)

    token = anyio.run(call)

    assert token["token_type"] == OAUTH["token_response"]["token_type"]
    assert token["scope"] == OAUTH["token_response"]["scope"]
    assert token["expires_in"] == OAUTH["token_response"]["expires_in"]
    assert oauth.provider.accepts_access_token(token["access_token"])
    assert not oauth.provider.accepts_access_token("not-a-token")


def test_a_replayed_code_is_refused(tmp_path: Path) -> None:
    """A code is consumed by the exchange that spends it."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> tuple[httpx.Response, httpx.Response]:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            data = {
                "grant_type": "authorization_code",
                "code": code,
                "code_verifier": VERIFIER,
                "redirect_uri": REDIRECT_URI,
                "client_id": registration["client_id"],
                "client_secret": registration["client_secret"],
            }
            first = await client.post("/token", data=data)
            second = await client.post("/token", data=data)
        return first, second

    first, second = anyio.run(call)

    assert first.status_code == 200
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_grant"


def test_the_wrong_verifier_is_refused(tmp_path: Path) -> None:
    """The PKCE check is what makes the code useless to anyone else."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            return await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": "the-wrong-verifier",
                    "redirect_uri": REDIRECT_URI,
                    "client_id": registration["client_id"],
                    "client_secret": registration["client_secret"],
                },
            )

    response = anyio.run(call)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_the_wrong_password_is_refused(tmp_path: Path) -> None:
    """The form asks for the shared secret, and the secret is checked."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            return await client.post(
                "/authorize",
                data={**_params(registration["client_id"]), "password": "not-the-secret"},
            )

    response = anyio.run(call)

    assert response.status_code == 400
    assert "location" not in response.headers


def test_the_refresh_token_issues_a_new_access_token(tmp_path: Path) -> None:
    """The refresh token is spent by the refresh that uses it."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> tuple[httpx.Response, httpx.Response]:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            token = await _token(client, registration, code)
            data = {
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "client_id": registration["client_id"],
                "client_secret": registration["client_secret"],
            }
            first = await client.post("/token", data=data)
            second = await client.post("/token", data=data)
        return first, second

    first, second = anyio.run(call)

    assert first.status_code == 200
    assert first.json()["access_token"]
    assert second.status_code == 400
    assert second.json()["error"] == "invalid_grant"


def test_the_client_registers(tmp_path: Path) -> None:
    """The registration endpoint answers with the client."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.post("/register", json={"redirect_uris": [REDIRECT_URI]})

    response = anyio.run(call)

    assert response.status_code == 201
    assert response.json()["client_id"]


def test_the_authorization_form_is_served(tmp_path: Path) -> None:
    """The form carries the request on, so the submission keeps it."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            return await client.get("/authorize", params=_params(registration["client_id"]))

    response = anyio.run(call)

    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert CHALLENGE in response.text
    assert "password" in response.text


def test_the_form_submission_redirects_with_a_code(tmp_path: Path) -> None:
    """The submission answers with the redirect the client asked for."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            return await client.post(
                "/authorize",
                data={**_params(registration["client_id"]), "password": PASSWORD},
            )

    response = anyio.run(call)

    assert response.status_code == 302
    assert response.headers["location"].startswith(REDIRECT_URI)
    assert "code=" in response.headers["location"]
    assert "state=the-state" in response.headers["location"]


def test_the_token_endpoint_issues_a_token(tmp_path: Path) -> None:
    """The endpoint answers with the contract's token response."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> dict[str, Any]:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            return await _token(client, registration, code)

    token = anyio.run(call)

    assert token["token_type"] == OAUTH["token_response"]["token_type"]
    assert token["expires_in"] == OAUTH["token_response"]["expires_in"]
    assert token["refresh_token"]


def test_the_mcp_route_wants_an_access_token(tmp_path: Path) -> None:
    """Without a bearer the MCP route is the contract's 401."""
    oauth = OAuthServer(PASSWORD)
    app = remote.build_app(_catalog(tmp_path), oauth=oauth)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    async def call() -> tuple[httpx.Response, httpx.Response]:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            token = await _token(client, registration, code)
        async with _Host(app) as url, httpx.AsyncClient(base_url=url) as client:
            anonymous = await client.post(remote.MCP_PATH, json=body)
            with_token = await client.post(
                remote.MCP_PATH,
                json=body,
                headers={"authorization": f"Bearer {token['access_token']}"},
            )
        return anonymous, with_token

    anonymous, with_token = anyio.run(call)

    assert anonymous.status_code == 401
    assert anonymous.json() == AUTH["unauthorized_body"]["oauth"]
    assert with_token.status_code != 401


def test_the_shared_secret_is_not_a_bearer_in_oauth_mode(tmp_path: Path) -> None:
    """The secret unlocks the form; only the issued token opens the route."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.post(
                remote.MCP_PATH, json=body, headers={"authorization": f"Bearer {PASSWORD}"}
            )

    response = anyio.run(call)

    assert response.status_code == 401


def test_the_token_query_is_not_a_bearer_in_oauth_mode(tmp_path: Path) -> None:
    """OAuth mode has no query form: the bearer is an access token."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.post(f"{remote.MCP_PATH}?token={PASSWORD}", json=body)

    response = anyio.run(call)

    assert response.status_code == 401


@pytest.mark.parametrize("path", ["/.well-known/oauth-protected-resource/mcp"])
def test_the_protected_resource_of_the_mcp_alias_is_served(tmp_path: Path, path: str) -> None:
    """The alias has its own protected-resource document."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.get(path)

    response = anyio.run(call)

    assert response.status_code == 200
    assert response.json()["resource"].endswith("/mcp")


# -- the body limit of the authorization endpoint ----------------------------


def test_the_authorize_body_over_the_limit_is_refused(tmp_path: Path) -> None:
    """A body over the limit is refused before the form is parsed.

    The form is the one endpoint an unauthenticated client may POST to, so
    the limit has to be the SDK's own: it counts the declared length before
    the body is read.
    """
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))
    body = b"x" * (DEFAULT_MAX_REQUEST_BODY_SIZE + 1)

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.post(
                "/authorize",
                content=body,
                headers={"content-type": "application/x-www-form-urlencoded"},
            )

    response = anyio.run(call)

    assert OAUTH["body_limits"]["max_request_body_bytes"] == DEFAULT_MAX_REQUEST_BODY_SIZE
    assert response.status_code == 413
    assert "password" not in response.text


def test_the_authorize_body_over_the_limit_is_refused_without_a_content_length(
    tmp_path: Path,
) -> None:
    """A body that arrives in chunks is counted too.

    A declared length is a claim, and a chunked body carries none: the
    limit has to count the bytes that actually arrive.
    """
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))
    chunk = b"x" * (1024 * 1024)

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(5):
            yield chunk

    async def call() -> httpx.Response:
        async with _client(app) as client:
            return await client.post(
                "/authorize",
                content=chunks(),
                headers={"content-type": "application/x-www-form-urlencoded"},
            )

    response = anyio.run(call)

    assert response.status_code == 413
    assert "password" not in response.text


def test_the_body_limit_does_not_change_the_ordinary_answers(tmp_path: Path) -> None:
    """A form that fits is answered as before: a code, or a refusal."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> tuple[httpx.Response, httpx.Response]:
        async with _client(app) as client:
            registration = await _register(client)
            good = await client.post(
                "/authorize",
                data={**_params(registration["client_id"]), "password": PASSWORD},
            )
            bad = await client.post(
                "/authorize",
                data={**_params(registration["client_id"]), "password": "not-the-secret"},
            )
        return good, bad

    good, bad = anyio.run(call)

    assert good.status_code == 302
    assert "code=" in good.headers["location"]
    assert bad.status_code == 400
    assert "not-the-secret" not in bad.text


# -- the trust of a proxy behind a real server -------------------------------


class _ProjectHost:
    """A loopback port served by the project's own server construction.

    The ASGI transport of the test client always reports the same peer, so
    only a real server can show what the server believes about the proxy in
    front of it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.url = ""
        self.server: Any = None

    async def __aenter__(self) -> str:
        self.server = remote.build_server(self.app, host="127.0.0.1", port=0)
        self.group = anyio.create_task_group()
        await self.group.__aenter__()
        self.group.start_soon(self.server.serve)
        while not self.server.started:
            await anyio.sleep(0.01)
        port = self.server.servers[0].sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        return self.url

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.server.should_exit = True
        for _ in range(200):
            if not self.server.started:
                break
            await anyio.sleep(0.01)
        await self.group.__aexit__(exc_type, exc, tb)  # ty: ignore[invalid-argument-type]


def test_a_trusted_proxy_publishes_its_address_behind_a_real_server(tmp_path: Path) -> None:
    """The forwarding headers are believed only after the PEER is checked.

    Uvicorn's own proxy-header middleware rewrites the peer into the address
    the client claims, and the trust decision would be made about the client
    instead of the proxy. This server turns that middleware off, so the peer
    stays the proxy and the decision stays here.
    """
    policy = IssuerPolicy(
        allowed_hosts=frozenset({"mcp.example.com", "localhost"}),
        trusted_proxies=frozenset({"127.0.0.1"}),
    )
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD, policy=policy))
    host = _ProjectHost(app)

    async def call() -> httpx.Response:
        async with host as url, httpx.AsyncClient(base_url=url) as client:
            return await client.get(
                "/.well-known/oauth-authorization-server",
                headers={
                    "host": "mcp.example.com",
                    "x-forwarded-proto": "https",
                    "x-forwarded-host": "mcp.example.com",
                    "x-forwarded-for": "203.0.113.9",
                },
            )

    response = anyio.run(call)

    assert response.status_code == 200
    assert response.json()["issuer"] == "https://mcp.example.com"
    assert host.server.config.proxy_headers is False


# -- the resource a token is bound to -----------------------------------------


def test_a_token_for_this_resource_is_accepted(tmp_path: Path) -> None:
    """A token issued for a resource this server serves opens the route."""
    oauth = OAuthServer(PASSWORD)
    app = remote.build_app(_catalog(tmp_path), oauth=oauth)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    resource = OAUTH["resource"]["supported"][0]

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"], resource=resource)
            token = await _token(client, registration, code)
            stored = await oauth.provider.load_access_token(token["access_token"])
            assert stored is not None
            assert stored.resource == resource
        async with _Host(app) as url, httpx.AsyncClient(base_url=url) as client:
            return await client.post(
                remote.MCP_PATH,
                json=body,
                headers={"authorization": f"Bearer {token['access_token']}"},
            )

    response = anyio.run(call)

    assert response.status_code != 401


def test_an_authorization_for_another_resource_is_refused(tmp_path: Path) -> None:
    """The resource is checked before a code is minted."""
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))

    async def call() -> tuple[httpx.Response, httpx.Response]:
        async with _client(app) as client:
            registration = await _register(client)
            posted = await client.post(
                "/authorize",
                data={
                    **_params(registration["client_id"]),
                    "password": PASSWORD,
                    "resource": "https://other.example.com",
                },
            )
            fetched = await client.get(
                "/authorize",
                params={
                    **_params(registration["client_id"]),
                    "resource": "https://other.example.com",
                },
            )
        return posted, fetched

    posted, fetched = anyio.run(call)

    assert posted.status_code == 400
    assert posted.json()["error"] == OAUTH["resource"]["refusal"]
    assert fetched.status_code == 400
    assert fetched.json()["error"] == OAUTH["resource"]["refusal"]


def test_a_token_for_another_resource_is_refused(tmp_path: Path) -> None:
    """A token issued for another server's resource does not open this one."""
    other = OAuthServer(PASSWORD, policy=IssuerPolicy(public_url="https://mcp.example.com"))
    other_app = remote.build_app(_catalog(tmp_path), oauth=other)
    app = remote.build_app(_catalog(tmp_path), oauth=OAuthServer(PASSWORD))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    async def call() -> httpx.Response:
        async with _client(other_app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            token = await _token(client, registration, code)
        async with _Host(app) as url, httpx.AsyncClient(base_url=url) as client:
            return await client.post(
                remote.MCP_PATH,
                json=body,
                headers={"authorization": f"Bearer {token['access_token']}"},
            )

    response = anyio.run(call)

    assert response.status_code == 401
    assert response.json() == AUTH["unauthorized_body"]["oauth"]


def test_the_refresh_keeps_the_resource(tmp_path: Path) -> None:
    """A refreshed token is bound to the same resource."""
    oauth = OAuthServer(PASSWORD)
    app = remote.build_app(_catalog(tmp_path), oauth=oauth)
    resource = OAUTH["resource"]["supported"][1]

    async def call() -> Any:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"], resource=resource)
            token = await _token(client, registration, code)
            refreshed = await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                    "client_id": registration["client_id"],
                    "client_secret": registration["client_secret"],
                },
            )
            assert refreshed.status_code == 200, refreshed.text
            return await oauth.provider.load_access_token(refreshed.json()["access_token"])

    stored = anyio.run(call)

    assert stored is not None
    assert stored.resource == resource


def test_a_token_without_a_binding_is_refused() -> None:
    """A token that was issued for no resource at all opens nothing.

    A provider that was told no canonical address issues tokens with no
    binding, and the gate refuses them: a token is only good for a resource.
    """
    provider = McpOAuthProvider()
    verifier = OAuthTokenVerifier(provider, IssuerPolicy())
    client = OAuthClientInformationFull(
        client_id="client-1", redirect_uris=[AnyHttpUrl(REDIRECT_URI)]
    )

    async def call() -> str:
        redirect = await provider.authorize(
            client,
            AuthorizationParams(
                state=None,
                scopes=["mcp"],
                code_challenge=CHALLENGE,
                redirect_uri=AnyHttpUrl(REDIRECT_URI),
                redirect_uri_provided_explicitly=True,
                resource=None,
            ),
        )
        code = redirect.split("code=")[1].split("&")[0]
        stored = await provider.load_authorization_code(client, code)
        assert stored is not None
        token = await provider.exchange_authorization_code(client, stored)
        return token.access_token

    access_token = anyio.run(call)

    assert not verifier.accepts(access_token)


# -- the lives of the credentials --------------------------------------------


def _server_with_lives(**lives: int) -> OAuthServer:
    """An OAuth server whose credentials live the lives the test gives.

    The lives of the contract are long, and a test that has to wait one
    out is a slow test: the test asks for shorter ones instead.
    """
    policy = IssuerPolicy()
    provider = McpOAuthProvider(default_resource=policy.local_origin, **lives)
    return OAuthServer(PASSWORD, policy=policy, provider=provider)


def test_the_lives_are_the_contract_lives() -> None:
    """The lives the code gives are the lives the contract fixes."""
    assert OAUTH["lifetimes"]["authorization_code_secs"] == AUTHORIZATION_CODE_TTL
    assert OAUTH["lifetimes"]["access_token_secs"] == ACCESS_TOKEN_TTL
    assert OAUTH["lifetimes"]["refresh_token_secs"] == REFRESH_TOKEN_TTL


def test_an_expired_authorization_code_is_refused(tmp_path: Path) -> None:
    """A code whose life is over buys no token."""
    app = remote.build_app(_catalog(tmp_path), oauth=_server_with_lives(code_ttl=-1))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            return await client.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": VERIFIER,
                    "redirect_uri": REDIRECT_URI,
                    "client_id": registration["client_id"],
                    "client_secret": registration["client_secret"],
                },
            )

    response = anyio.run(call)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "expired" in response.json()["error_description"]


def test_an_expired_access_token_is_refused(tmp_path: Path) -> None:
    """A token whose life is over opens no route."""
    app = remote.build_app(_catalog(tmp_path), oauth=_server_with_lives(token_ttl=-1))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            token = await _token(client, registration, code)
        async with _Host(app) as url, httpx.AsyncClient(base_url=url) as client:
            return await client.post(
                remote.MCP_PATH,
                json=body,
                headers={"authorization": f"Bearer {token['access_token']}"},
            )

    response = anyio.run(call)

    assert response.status_code == 401
    assert response.json() == AUTH["unauthorized_body"]["oauth"]


def test_an_expired_refresh_token_is_refused(tmp_path: Path) -> None:
    """A refresh token whose life is over buys no token."""
    app = remote.build_app(_catalog(tmp_path), oauth=_server_with_lives(refresh_ttl=-1))

    async def call() -> httpx.Response:
        async with _client(app) as client:
            registration = await _register(client)
            code = await _authorize(client, registration["client_id"])
            token = await _token(client, registration, code)
            return await client.post(
                "/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": token["refresh_token"],
                    "client_id": registration["client_id"],
                    "client_secret": registration["client_secret"],
                },
            )

    response = anyio.run(call)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"
    assert "expired" in response.json()["error_description"]
