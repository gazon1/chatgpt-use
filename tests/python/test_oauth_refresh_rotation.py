"""The rotation of a refresh token (review finding, round 8).

Round 7 found the rotation was not atomic. The exchange removed the refresh
token, did not look at whether it was there, and issued a new pair anyway —
so two requests that presented the same valid refresh token were both served,
and a replayed token produced a second set of live credentials.

The rotation is now one critical section: the check, the removal and the
issuance happen under the same lock. This file holds the regression test.
"""

from __future__ import annotations

import threading
from typing import Any

import anyio
from mcp.server.auth.provider import AuthorizationParams, TokenError
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl

from chatgpt_use.adapters.mcp.oauth import McpOAuthProvider

#: How long a worker waits for the other one, and how long the test
#: waits for the workers. A worker that dies must not hang the suite.
TIMEOUT = 10

REDIRECT_URI = "https://client.example.com/callback"
CODE_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
SCOPE = "mcp"


def _a_client() -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id="the-client",
        client_secret="the-secret",
        redirect_uris=[AnyUrl(REDIRECT_URI)],
    )


def _a_provider_with_a_refresh_token() -> tuple[McpOAuthProvider, OAuthClientInformationFull, str]:
    """A provider that has issued one refresh token, the way the flow does."""

    async def mint() -> tuple[McpOAuthProvider, OAuthClientInformationFull, str]:
        provider = McpOAuthProvider()
        client = _a_client()
        await provider.register_client(client)
        redirect = await provider.authorize(
            client,
            AuthorizationParams(
                state="the-state",
                scopes=[SCOPE],
                code_challenge=CODE_CHALLENGE,
                redirect_uri=AnyUrl(REDIRECT_URI),
                redirect_uri_provided_explicitly=True,
            ),
        )
        code = redirect.split("code=")[1].split("&")[0]
        authorization_code = await provider.load_authorization_code(client, code)
        assert authorization_code is not None
        token = await provider.exchange_authorization_code(client, authorization_code)
        assert token.refresh_token is not None
        return provider, client, token.refresh_token

    return anyio.run(mint)


def test_a_refresh_token_cannot_be_spent_by_two_requests_at_once() -> None:
    """One refresh token, two exchanges at the same time: one of them is a replay.

    The SDK loads the refresh token before it exchanges it, so both requests
    are inside the window the load opens. The exchange itself has to decide
    which one of them spends the token.
    """
    provider, client, refresh_token = _a_provider_with_a_refresh_token()
    both_loaded = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def spend() -> None:
        async def exchange() -> None:
            loaded = await provider.load_refresh_token(client, refresh_token)
            assert loaded is not None
            try:
                both_loaded.wait(timeout=TIMEOUT)
            except threading.BrokenBarrierError:
                # The other worker never came: the barrier breaks, and the
                # outcome says so instead of the suite hanging.
                outcome = "no-peer"
            else:
                try:
                    await provider.exchange_refresh_token(client, loaded, [SCOPE])
                except TokenError as error:
                    outcome = error.error
                else:
                    outcome = "issued"
            with lock:
                outcomes.append(outcome)

        anyio.run(exchange)

    threads = [threading.Thread(target=spend) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=TIMEOUT)

    assert not any(thread.is_alive() for thread in threads), "a worker did not finish"
    assert sorted(outcomes) == ["invalid_grant", "issued"], outcomes


def test_a_refresh_token_is_not_reissued_when_it_is_replayed() -> None:
    """The replay is refused, and the spent token is gone for good."""
    provider, client, refresh_token = _a_provider_with_a_refresh_token()

    async def exchange() -> Any:
        loaded = await provider.load_refresh_token(client, refresh_token)
        assert loaded is not None
        await provider.exchange_refresh_token(client, loaded, [SCOPE])
        return await provider.load_refresh_token(client, refresh_token)

    assert anyio.run(exchange) is None
