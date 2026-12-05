"""The OAuth 2.1 authorization server of the remote MCP server (oauth mode).

The server is the official MCP SDK's (`mcp.server.auth`): the discovery and
protected-resource documents, the dynamic client registration, the
authorization-code flow with PKCE and the token endpoint are the SDK's
handlers, models and error semantics.

Two things are this project's own, and both are deliberate:

- the AUTHORIZATION FORM. The SDK approves an authorization request and
  redirects at once; here the operator has to unlock the authorization with
  the shared secret first, so the SDK's handler is subclassed to put that step
  in front of it. The SDK's own validation still decides whether the request
  is a good one, and the SDK still mints the code.
- the ISSUER. The tunnel in front of the server is the public address, and a
  client compares the issuer in the metadata with the address it talks to.
  The issuer is therefore an address the OPERATOR configures
  (`CHATGPT_USE_PUBLIC_URL`), never one the request carries: a `Host` or an
  `X-Forwarded-Proto` header is the client's own words, and publishing them
  would let a client point the metadata at an address it chose.

The state is process-local: the clients, the codes and the tokens live in this
process and do not survive a restart.
"""

from __future__ import annotations

import hmac
import os
import re
import secrets
import threading
import time
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from typing import Any
from urllib.parse import urlsplit

from mcp.server.auth.errors import stringify_pydantic_error
from mcp.server.auth.handlers.authorize import AuthorizationHandler, AuthorizationRequest
from mcp.server.auth.handlers.metadata import MetadataHandler, ProtectedResourceMetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    REGISTRATION_PATH,
    build_metadata,
    cors_middleware,
    create_auth_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE, RequestBodyLimitMiddleware
from mcp.shared.auth import (
    InvalidRedirectUriError,
    InvalidScopeError,
    OAuthClientInformationFull,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)
from mcp.shared.inbound import MCP_PROTOCOL_VERSION_HEADER
from pydantic import AnyHttpUrl, ValidationError
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, request_response
from starlette.types import ASGIApp

from ...domain.defaults import DEFAULT_HOST, MCP_PORT

__all__ = [
    "ACCESS_TOKEN_TTL",
    "ALLOWED_HOSTS_ENV",
    "AUTHORIZATION_CODE_TTL",
    "CAPACITY_REFUSAL",
    "CLIENT_IDLE_TTL",
    "MAX_REGISTERED_CLIENTS",
    "PUBLIC_URL_ENV",
    "REFRESH_TOKEN_TTL",
    "SCOPE",
    "TRUSTED_PROXIES_ENV",
    "IssuerPolicy",
    "McpOAuthProvider",
    "OAuthApp",
    "OAuthServer",
    "OAuthTokenVerifier",
    "SecretAuthorizationHandler",
    "build_oauth_routes",
    "policy_from_env",
]

#: `contract.json` → `oauth.lifetimes.authorization_code_secs`.
AUTHORIZATION_CODE_TTL = 600

#: `contract.json` → `oauth.lifetimes.access_token_secs`.
ACCESS_TOKEN_TTL = 3600

#: `contract.json` → `oauth.lifetimes.refresh_token_secs`.
REFRESH_TOKEN_TTL = 30 * 24 * 3600

#: The one scope this server has: `contract.json` → `oauth.discovery.scopes_supported`.
SCOPE = "mcp"

#: `contract.json` → `oauth.registration_limits.max_registered_clients`.
MAX_REGISTERED_CLIENTS = 64

#: `contract.json` → `oauth.registration_limits.client_idle_ttl_secs`.
CLIENT_IDLE_TTL = 3600

#: The answer a registration gets when the registry is full. The SDK has no
#: word for it, so the server writes its own.
CAPACITY_REFUSAL = "the server holds the maximum number of registered clients"

#: Whether the registration being served was refused for capacity.
#:
#: The SDK catches the provider's refusal and answers with its own shape (a
#: 400 with the SDK's error code), so the handler has to know that the
#: refusal happened to answer with the server's own 503 instead. It is a
#: context variable, so one request's refusal cannot become another's
#: answer.
_CAPACITY_REFUSED: ContextVar[bool] = ContextVar("oauth_capacity_refused", default=False)

#: The path of the discovery document (RFC 8414).
DISCOVERY_PATH = "/.well-known/oauth-authorization-server"

#: The path of the protected-resource document (RFC 9728), and the one for
#: the `/mcp` alias of the tools route.
PROTECTED_RESOURCE_PATH = "/.well-known/oauth-protected-resource"
PROTECTED_RESOURCE_MCP_PATH = "/.well-known/oauth-protected-resource/mcp"

#: The paths this project serves itself: the discovery document is built per
#: request (the issuer follows the request), and the authorization step is
#: the form in front of the SDK's handler.
_OWNED_PATHS = (DISCOVERY_PATH, "/authorize")

#: The issuer `create_auth_routes` is called with. Only the metadata it
#: builds uses it, and that metadata is replaced by the per-request one, so
#: this is a value the SDK accepts rather than one the server publishes.
_PLACEHOLDER_ISSUER = AnyHttpUrl("http://localhost:8788")

#: The canonical public URL of this server — the issuer a client compares
#: the metadata with. It is the only way the issuer can name an address the
#: operator configured; without it the server is local, and its issuer is
#: the address it binds.
PUBLIC_URL_ENV = "CHATGPT_USE_PUBLIC_URL"

#: The hosts this server may be addressed by, comma separated. A request
#: that carries any other `Host` is refused where the issuer is published.
ALLOWED_HOSTS_ENV = "CHATGPT_USE_ALLOWED_HOSTS"

#: The proxies whose forwarding headers are believed, comma separated. A
#: request from any other client is not.
TRUSTED_PROXIES_ENV = "CHATGPT_USE_TRUSTED_PROXIES"

#: The hosts a local server answers to.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: A name a server can be addressed by: letters, digits, hyphens and dots.
_HOST_NAME = re.compile(r"[a-z0-9]([a-z0-9_-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9_-]*[a-z0-9])?)*\Z")

#: The path of the `/mcp` alias of the tools route. It is the second
#: address this server is published under, and the second resource a token
#: may be issued for.
_RESOURCE_ALIAS = "/mcp"


@dataclass(frozen=True, slots=True)
class IssuerPolicy:
    """Where the issuer comes from, and who is allowed to say so.

    The issuer is published in the discovery and the protected-resource
    documents, and the client compares it with the address it talks to. So
    it has to be an address the operator controls — never one the request
    carries.

    Three sources, in this order:

    - `public_url`: the canonical address of a server that is not local (a
      tunnel, a reverse proxy). It is published as it is.
    - a TRUSTED PROXY: the forwarding headers of a request that came from
      one of `trusted_proxies` are believed — and the host they name has to
      be on the allowlist, so a proxy that forwards a host nobody allowed
      cannot publish an issuer the operator does not control.
    - `local_origin`: the address this server binds, for a server that is
      only reachable from the machine it runs on.

    A request whose `Host` is not on the allowlist is refused where the
    issuer is published. The tools route is not: it publishes no issuer,
    and it is reached through the very tunnel whose host the operator may
    not be able to enumerate.
    """

    public_url: str | None = None
    allowed_hosts: frozenset[str] = field(default_factory=lambda: _LOCAL_HOSTS)
    trusted_proxies: frozenset[str] = frozenset()
    local_origin: str = f"http://localhost:{MCP_PORT}"

    def allows(self, host: str | None) -> bool:
        """Is this `Host` one this server answers to?

        A request without a `Host` header is answered: HTTP/1.0 says
        nothing about the address, and there is nothing to compare.
        """
        if host is None:
            return True
        name = _host_name(host)
        return name is not None and name in self.allowed_hosts


#: The policy of a server that is only reachable locally, and that nobody
#: configured: the address it binds, and the local hosts.
DEFAULT_ISSUER_POLICY = IssuerPolicy()


def policy_from_env(*, host: str = DEFAULT_HOST, port: int = MCP_PORT) -> IssuerPolicy:
    """The issuer policy of this process, from the environment.

    `CHATGPT_USE_PUBLIC_URL` names the canonical address of a server that
    is not local (a tunnel, a reverse proxy); `CHATGPT_USE_ALLOWED_HOSTS`
    names the hosts the server may be addressed by;
    `CHATGPT_USE_TRUSTED_PROXIES` names the proxies whose forwarding
    headers are believed.

    The version of the address that is published is the one the operator
    configured — the bind address alone cannot name the tunnel in front of
    the server, and the tunnel's host is exactly what a client compares.
    """
    public_url = (os.environ.get(PUBLIC_URL_ENV) or "").strip().rstrip("/")
    allowed = {
        name.strip().lower()
        for name in (os.environ.get(ALLOWED_HOSTS_ENV) or "").split(",")
        if name.strip()
    }
    proxies = {
        name.strip()
        for name in (os.environ.get(TRUSTED_PROXIES_ENV) or "").split(",")
        if name.strip()
    }
    if public_url:
        name = urlsplit(public_url).hostname
        if name:
            allowed.add(name.lower())
    allowed |= _local_names(host)
    return IssuerPolicy(
        public_url=public_url or None,
        allowed_hosts=frozenset(allowed),
        trusted_proxies=frozenset(proxies),
        local_origin=f"http://{_local_name(host)}:{port}",
    )


def _authority(value: str) -> tuple[str, str] | None:
    """The name and the port of an authority, or None if it is not one.

    An authority is a name and, at most, a port. A userinfo part, an empty
    name or a stray character is not an address this server answers to, so
    it is REFUSED instead of trimmed: `mcp.example.com:443@attacker.example`
    names `attacker.example`, and trimming it at the first colon would
    publish the other name.

    An IPv6 literal is named without its brackets — `::1`, the way the
    allowlist writes it — and the brackets are put back when the issuer is
    built.
    """
    text = (value or "").strip().lower()
    if not text or "@" in text:
        return None
    if text.startswith("["):  # an IPv6 literal
        end = text.find("]")
        if end == -1:
            return None
        name = text[1:end]
        rest = text[end + 1 :]
        if rest and not rest.startswith(":"):
            return None
        port = rest[1:] if rest else ""
        if not name or not all(char in "0123456789abcdef:." for char in name):
            return None
    else:
        name, sep, port = text.rpartition(":")
        if not sep:
            name, port = text, ""
        if not _HOST_NAME.match(name):
            return None
    if port and (not port.isascii() or not port.isdigit() or len(port) > 5):
        return None
    return name, port


def _host_name(host: str) -> str | None:
    """The name of a `Host` header, without its port."""
    parsed = _authority(host)
    return parsed[0] if parsed is not None else None


def _local_name(host: str) -> str:
    """The name a local server is addressed by.

    A server bound to every interface has no name of its own, and one bound
    to the loopback is reached as `localhost` — the contract's issuer.
    """
    name = (host or "").strip().lower()
    if name in ("", "0.0.0.0", "::", "::0", "127.0.0.1", "localhost"):  # noqa: S104 - names to recognise, not addresses to bind
        return "localhost"
    return name


def _local_names(host: str) -> set[str]:
    """The hosts a local server answers to."""
    return set(_LOCAL_HOSTS) | {_local_name(host)}


#: The registration options: any client may register, and the only scope
#: there is.
REGISTRATION_OPTIONS = ClientRegistrationOptions(
    enabled=True,
    valid_scopes=[SCOPE],
    default_scopes=[SCOPE],
)


@dataclass
class _RegisteredClient:
    """A registered client, and the moment it stops being used.

    A registration that nobody comes back to is not kept forever: it expires
    after the idle time, so an abandoned registration frees its slot.
    """

    info: OAuthClientInformationFull
    expires_at: float


class McpOAuthProvider(
    OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]
):
    """The authorization server's state: the clients, the codes and the tokens.

    The state is in this object, so a server has its own tokens and a test
    has its own — there is no process-wide state to leak between them.
    """

    def __init__(
        self,
        *,
        code_ttl: int = AUTHORIZATION_CODE_TTL,
        token_ttl: int = ACCESS_TOKEN_TTL,
        refresh_ttl: int = REFRESH_TOKEN_TTL,
        client_ttl: int = CLIENT_IDLE_TTL,
        max_clients: int = MAX_REGISTERED_CLIENTS,
        default_resource: str | None = None,
    ) -> None:
        self._code_ttl = code_ttl
        self._token_ttl = token_ttl
        self._refresh_ttl = refresh_ttl
        self._client_ttl = client_ttl
        self._max_clients = max_clients
        #: The resource a token is bound to when the client names none: the
        #: canonical address of this server.
        self._default_resource = default_resource
        self._lock = threading.Lock()
        self._clients: dict[str, _RegisteredClient] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshToken] = {}

    # -- the clients ------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        """The client of this id, if it is registered and not expired.

        A client that is looked up is a client in use, so its registration
        lives another idle period.
        """
        with self._lock:
            self._prune_clients()
            registered = self._clients.get(client_id)
            if registered is None:
                return None
            registered.expires_at = time.time() + self._client_ttl
            return registered.info

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Record a client, if there is room for one.

        The registry is bounded: a registration that arrives when the
        registry is full is refused rather than remembered, so a client that
        can reach the endpoint cannot make the server grow without end.
        """
        with self._lock:
            self._prune_clients()
            known = client_info.client_id in self._clients
            if not known and len(self._clients) >= self._max_clients:
                _CAPACITY_REFUSED.set(True)
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description=CAPACITY_REFUSAL,
                )
            self._clients[client_info.client_id] = _RegisteredClient(
                info=client_info,
                expires_at=time.time() + self._client_ttl,
            )

    def has_room_for_a_client(self) -> bool:
        """Is there a slot for one more client?

        The registration endpoint asks this before it mints anything, so a
        client that arrives when the registry is full is refused with the
        server's own answer instead of the SDK's.
        """
        with self._lock:
            self._prune_clients()
            return len(self._clients) < self._max_clients

    # -- the flow ---------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Mint the authorization code and answer with the redirect."""
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_codes()
            self._codes[code] = AuthorizationCode(
                code=code,
                scopes=params.scopes or _registered_scopes(client),
                expires_at=time.time() + self._code_ttl,
                client_id=client.client_id,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource or self._default_resource,
            )
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            return self._codes.get(authorization_code)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        """The code is consumed by the exchange: a second attempt fails."""
        with self._lock:
            code = self._codes.pop(authorization_code.code, None)
            if code is None:
                raise TokenError(
                    error="invalid_grant", error_description="authorization code does not exist"
                )
            return self._issue_locked(code.scopes, code.client_id, code.resource)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        with self._lock:
            return self._refresh_tokens.get(refresh_token)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        """The refresh token is rotated: the old one stops working.

        The rotation is ONE critical section: the check, the removal and the
        issuance happen under the same lock. A token that is not there any
        more is a replay, and a replay gets nothing — two requests that
        present the same refresh token cannot both be served.
        """
        with self._lock:
            stored = self._refresh_tokens.pop(refresh_token.token, None)
            if stored is None:
                raise TokenError(
                    error="invalid_grant", error_description="refresh token does not exist"
                )
            return self._issue_locked(scopes, refresh_token.client_id, refresh_token.resource)

    # -- the tokens -------------------------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._lock:
            self._prune_tokens()
            return self._tokens.get(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with self._lock:
            self._tokens.pop(token.token, None)
            self._refresh_tokens.pop(token.token, None)

    @property
    def resources(self) -> frozenset[str]:
        """The resources this provider issues tokens for.

        A provider that was told no canonical address issues tokens with no
        binding at all — and the gate refuses those.
        """
        if self._default_resource is None:
            return frozenset()
        return frozenset({self._default_resource, f"{self._default_resource}{_RESOURCE_ALIAS}"})

    def accepts_access_token(
        self, token: str | None, resources: frozenset[str] | None = None
    ) -> bool:
        """Is this a live access token of THIS server, issued for a resource it serves?

        The tool route's gate asks this synchronously, so the answer comes
        from the same state the SDK's verifier reads.

        A token is bound to the resource it was issued for (RFC 8707), so a
        token issued for another resource — or for none at all — is not
        accepted here.
        """
        if token is None:
            return False
        with self._lock:
            self._prune_tokens()
            stored = self._tokens.get(token)
            if stored is None:
                return False
            allowed = self.resources if resources is None else resources
            return stored.resource is not None and stored.resource in allowed

    # -- the state --------------------------------------------------------

    def _issue_locked(self, scopes: list[str], client_id: str, resource: str | None) -> OAuthToken:
        """A fresh access token and a fresh refresh token.

        The caller holds the lock: the issuance is part of the rotation, and
        a rotation that is not atomic is a replay.
        """
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        now = time.time()
        self._prune_tokens()
        self._tokens[access_token] = AccessToken(
            token=access_token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(now + self._token_ttl),
            resource=resource,
        )
        self._refresh_tokens[refresh_token] = RefreshToken(
            token=refresh_token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(now + self._refresh_ttl),
            resource=resource,
        )
        return OAuthToken(
            access_token=access_token,
            expires_in=self._token_ttl,
            scope=" ".join(scopes) or None,
            refresh_token=refresh_token,
        )

    def _prune_clients(self) -> None:
        """The registrations nobody came back to are let go."""
        now = time.time()
        for client_id in [
            client_id for client_id, entry in self._clients.items() if entry.expires_at <= now
        ]:
            del self._clients[client_id]

    def _prune_codes(self) -> None:
        now = time.time()
        for code in [c for c, e in self._codes.items() if e.expires_at < now]:
            del self._codes[code]

    def _prune_tokens(self) -> None:
        now = time.time()
        for token in [
            t for t, e in self._tokens.items() if e.expires_at is not None and e.expires_at < now
        ]:
            del self._tokens[token]
        for token in [
            t
            for t, e in self._refresh_tokens.items()
            if e.expires_at is not None and e.expires_at < now
        ]:
            del self._refresh_tokens[token]


def _registered_scopes(client: OAuthClientInformationFull) -> list[str]:
    """The scopes the client registered for, when it asked for none."""
    return client.scope.split() if client.scope else []


@dataclass
class CappedRegistrationHandler(RegistrationHandler):
    """The SDK's registration handler, with the registry's capacity in front.

    The SDK's refusal vocabulary has no word for "the server is full" — its
    codes are all about the client's metadata — so the capacity is answered
    here, with the error a server uses when it cannot take the request now.
    """

    async def handle(self, request: Request) -> Response:
        # The capacity is decided by the provider, in its own critical
        # section, when the client is actually recorded: a check here would
        # be a guess, and two registrations could both pass it and one of
        # them would be refused with the SDK's shape instead of this
        # server's.
        marker = _CAPACITY_REFUSED.set(False)
        try:
            response = await super().handle(request)
        finally:
            refused = _CAPACITY_REFUSED.get()
            _CAPACITY_REFUSED.reset(marker)
        if refused:
            return JSONResponse(
                {"error": "temporarily_unavailable", "error_description": CAPACITY_REFUSAL},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return response


@dataclass
class SecretAuthorizationHandler(AuthorizationHandler):
    """The SDK's authorization handler, with the shared secret in front of it.

    The SDK approves a request and redirects at once. Here the operator has to
    unlock the authorization with the shared secret, so the GET serves a form
    and the POST checks the secret before the SDK's own handling takes over:
    from there on the SDK validates the request and mints the code.
    """

    secret: str = ""
    policy: IssuerPolicy = DEFAULT_ISSUER_POLICY

    async def handle(self, request: Request) -> Response:
        if request.method != "POST":
            return await self._form(request)
        form = await request.form()
        presented = form.get("password")
        if not isinstance(presented, str) or not hmac.compare_digest(presented, self.secret):
            fields = {name: value for name, value in form.items() if isinstance(value, str)}
            return HTMLResponse(
                _form_html(_hidden_fields(fields), "wrong password"),
                status_code=400,
            )
        refusal = self._resource_refusal(request, form.get("resource"))
        if refusal is not None:
            return refusal
        return await super().handle(request)

    async def _form(self, request: Request) -> Response:
        """The authorization form: a password field and the request it came with.

        The request is checked first, with the SDK's own models: a request
        that is not a good one gets the SDK's refusal and not a form to fill
        in.
        """
        params = request.query_params
        refusal = await self._refusal(request, params)
        if refusal is not None:
            return refusal
        return HTMLResponse(_form_html(_hidden_fields(params)))

    async def _refusal(self, request: Request, params: Mapping[str, str]) -> Response | None:
        """The SDK's refusal for a request that is not a good one."""
        try:
            parsed = AuthorizationRequest.model_validate(params)
        except ValidationError as error:
            return _error("invalid_request", stringify_pydantic_error(error))
        client = await self.provider.get_client(parsed.client_id)
        if client is None:
            return _error("invalid_request", f"Client ID '{parsed.client_id}' not found")
        try:
            client.validate_redirect_uri(parsed.redirect_uri)
            client.validate_scope(parsed.scope)
        except (InvalidRedirectUriError, InvalidScopeError) as error:
            return _error("invalid_request", error.message)
        return self._resource_refusal(request, parsed.resource)

    def _resource_refusal(self, request: Request, resource: object) -> Response | None:
        """The refusal for a resource this server does not serve.

        A token is bound to the resource it was issued for, so a resource
        this server does not serve cannot be issued for: the client is told
        now, instead of holding a token that is refused later.
        """
        if not isinstance(resource, str) or not resource:
            return None
        allowed = _resources(_peer(request), request.headers, self.policy)
        if resource in allowed:
            return None
        return _error(
            "invalid_request",
            f"the resource {resource!r} is not one this server serves",
        )


def _error(error: str, description: str) -> Response:
    """An OAuth error, in the shape the SDK's handlers use."""
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=400,
        headers={"Cache-Control": "no-store"},
    )


#: The request's own fields, as hidden inputs the form re-posts.
_HIDDEN_FIELDS = (
    "client_id",
    "redirect_uri",
    "response_type",
    "code_challenge",
    "code_challenge_method",
    "state",
    "scope",
    "resource",
)


def _hidden_fields(params: Mapping[str, str]) -> str:
    """The OAuth parameters of the request, as hidden inputs."""
    return "".join(
        f'<input type="hidden" name="{_escape(name)}" value="{_escape(params[name])}">'
        for name in _HIDDEN_FIELDS
        if name in params
    )


def _escape(text: str) -> str:
    """Escape a value for an HTML attribute."""
    return (
        text.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
    )


def _form_html(hidden: str, error: str = "") -> str:
    """The authorization form."""
    return _AUTHORIZE_FORM.replace("@@HIDDEN@@", hidden).replace("@@ERROR@@", _error_html(error))


def _error_html(error: str) -> str:
    """The refusal of the form, if there is one."""
    if not error:
        return ""
    return f'<p class="error">{_escape(error)}</p>'


_AUTHORIZE_FORM = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>MCP Server — Authorization</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         background:#f5f5f5; display:flex; align-items:center; justify-content:center;
         min-height:100vh; margin:0; }
  .card { background:#fff; border-radius:8px; padding:2rem 2.5rem;
           box-shadow:0 2px 12px rgba(0,0,0,.1); max-width:380px; width:100%; }
  h1 { font-size:1.2rem; margin:0 0 1.2rem; color:#111; }
  label { display:block; font-size:.85rem; color:#555; margin-bottom:.3rem; }
  input[type=password] { width:100%; padding:.55rem .75rem; border:1px solid #ccc;
                          border-radius:5px; font-size:1rem; box-sizing:border-box; }
  button { margin-top:1rem; width:100%; padding:.6rem; background:#0070f3; color:#fff;
           border:none; border-radius:5px; font-size:1rem; cursor:pointer; }
  button:hover { background:#0060df; }
  p.hint { font-size:.8rem; color:#888; margin-top:.8rem; }
  p.error { font-size:.85rem; color:#b00020; margin:0 0 .8rem; }
</style>
</head>
<body>
<div class="card">
  <h1>MCP Server Authorization</h1>
  @@ERROR@@
  <form method="POST" action="/authorize">
@@HIDDEN@@
    <label for="pw">Server password</label>
    <input type="password" id="pw" name="password" autofocus required>
    <button type="submit">Authorize</button>
  </form>
  <p class="hint">Enter the token shown at server startup.</p>
</div>
</body>
</html>"""


def _issuer(request: Request, policy: IssuerPolicy) -> str:
    """The issuer this server publishes.

    Never the request's own words: a `Host` or an `X-Forwarded-Proto`
    header is the client's, and the metadata would carry it straight into
    the comparison the client makes with the address it talks to.
    """
    if policy.public_url is not None:
        return policy.public_url
    forwarded = _forwarded_issuer(_peer(request), request.headers, policy)
    if forwarded is not None:
        return forwarded
    return policy.local_origin


def _peer(request: Request) -> str | None:
    """The address of the socket the request arrived on.

    It is the PEER — the proxy in front of the server, when there is one —
    and not the client behind it. The forwarding headers are believed only
    after this address is found on the list of trusted proxies.
    """
    client = request.client
    return client.host if client is not None else None


def _forwarded_issuer(
    peer: str | None, headers: Mapping[str, str], policy: IssuerPolicy
) -> str | None:
    """The issuer a TRUSTED proxy named, or None.

    Only a request that came from one of the configured proxies is
    believed, and the host it names has to be on the allowlist: a proxy
    that forwards a host nobody allowed would publish an issuer the
    operator does not control.

    The peer is the address of the socket the request arrived on. Uvicorn's
    own proxy-header middleware would rewrite it into the address the
    client claims, so this server turns that middleware off (in
    `remote.build_server`) and reads the forwarding headers here, where
    the trust decision is made.
    """
    if peer is None or peer not in policy.trusted_proxies:
        return None
    proto = (headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        return None
    forwarded = headers.get("x-forwarded-host") or headers.get("host") or ""
    forwarded = forwarded.split(",")[0].strip()
    parsed = _authority(forwarded)
    if parsed is None:
        return None
    name, port = parsed
    if name not in policy.allowed_hosts:
        return None
    # The issuer is built from the PARSED authority, not from the raw
    # header: what the client wrote is not what it is allowed to publish.
    host = f"[{name}]" if ":" in name else name
    authority = f"{host}:{port}" if port else host
    return f"{proto}://{authority}"


def _canonical_base(policy: IssuerPolicy) -> str:
    """The address this server is known by: the configured one, else its own.

    It is the base of the issuer and of the resources a token may be issued
    for — the same address, spelled the same way.
    """
    return policy.public_url or policy.local_origin


def _resources(
    peer: str | None, headers: Mapping[str, str], policy: IssuerPolicy
) -> frozenset[str]:
    """The resources this server serves (RFC 8707).

    The canonical address and its `/mcp` alias — the two the protected-
    resource document publishes — and, when a TRUSTED proxy forwards one,
    the address it names.
    """
    base = _canonical_base(policy)
    found = {base, f"{base}{_RESOURCE_ALIAS}"}
    if policy.public_url is None:
        forwarded = _forwarded_issuer(peer, headers, policy)
        if forwarded is not None:
            found |= {forwarded, f"{forwarded}{_RESOURCE_ALIAS}"}
    return frozenset(found)


def _scope_resources(scope: Mapping[str, Any] | None, policy: IssuerPolicy) -> frozenset[str]:
    """The resources of the request this scope belongs to.

    The scope carries the peer address and the headers of the request, so
    a trusted proxy's forwarding headers are read here the same way the
    authorization handler reads them.
    """
    if scope is None:
        return _resources(None, {}, policy)
    client = scope.get("client")
    peer = client[0] if client else None
    headers: dict[str, str] = {}
    for name, value in scope.get("headers") or ():
        headers[name.decode("latin-1").lower()] = value.decode("latin-1")
    return _resources(peer, headers, policy)


def _host_refused(request: Request, policy: IssuerPolicy) -> Response | None:
    """The refusal for a request that names a host this server is not."""
    host = request.headers.get("host")
    if policy.allows(host):
        return None
    return _error(
        "invalid_request",
        f"the host {host!r} is not one this server answers to; name it in "
        f"{ALLOWED_HOSTS_ENV} or set {PUBLIC_URL_ENV}",
    )


async def _discovery(request: Request, policy: IssuerPolicy) -> Response:
    """The authorization server metadata (RFC 8414), for THIS server's issuer."""
    refusal = _host_refused(request, policy)
    if refusal is not None:
        return refusal
    issuer = _issuer(request, policy)
    metadata = build_metadata(AnyHttpUrl(issuer), None, REGISTRATION_OPTIONS, RevocationOptions())
    return await MetadataHandler(_with_issuer(metadata, issuer)).handle(request)


def _with_issuer(metadata: OAuthMetadata, issuer: str) -> OAuthMetadata:
    """The metadata with the issuer spelled the way the client spelled it.

    A path-less issuer keeps its path-less form: RFC 8414 compares the
    issuer as a string, and the trailing slash a URL model adds would not
    match the address the client built the well-known path from.
    """
    return OAuthMetadata.model_validate({**metadata.model_dump(), "issuer": issuer})


async def _protected_resource(request: Request, policy: IssuerPolicy) -> Response:
    """The protected-resource metadata (RFC 9728), for THIS server's issuer."""
    refusal = _host_refused(request, policy)
    if refusal is not None:
        return refusal
    issuer = _issuer(request, policy)
    resource = f"{issuer}/mcp" if request.url.path.endswith("/mcp") else issuer
    metadata = ProtectedResourceMetadata.model_validate(
        {
            "resource": resource,
            "authorization_servers": [issuer],
            "scopes_supported": [SCOPE],
        }
    )
    return await ProtectedResourceMetadataHandler(metadata).handle(request)


def _body_limited(app: ASGIApp) -> ASGIApp:
    """The SDK's own request-body limit, in bytes."""
    return RequestBodyLimitMiddleware(app, DEFAULT_MAX_REQUEST_BODY_SIZE)


def build_oauth_routes(
    provider: McpOAuthProvider,
    secret: str,
    policy: IssuerPolicy = DEFAULT_ISSUER_POLICY,
) -> list[Route]:
    """The OAuth endpoints: the SDK's, with the two this project owns replaced.

    Everything else — the token endpoint, the dynamic registration — is the
    SDK's own wiring, CORS and body limit included.
    """
    routes = [
        route
        for route in create_auth_routes(
            provider,
            _PLACEHOLDER_ISSUER,
            client_registration_options=REGISTRATION_OPTIONS,
        )
        if route.path not in (*_OWNED_PATHS, REGISTRATION_PATH)
    ]
    # The SDK's own registration route, with the capacity check in front
    # of it. The route is built the way the SDK builds it — CORS outermost, so
    # the body limit's own answer carries the CORS headers — because the SDK
    # takes the route out of its own list here.
    routes.append(
        Route(
            REGISTRATION_PATH,
            endpoint=CORSMiddleware(
                app=_body_limited(
                    request_response(
                        CappedRegistrationHandler(provider, REGISTRATION_OPTIONS).handle
                    )
                ),
                allow_origins="*",
                allow_methods=["POST", "OPTIONS"],
                allow_headers=[MCP_PROTOCOL_VERSION_HEADER],
            ),
            methods=["POST", "OPTIONS"],
        )
    )
    handler = SecretAuthorizationHandler(provider, secret, policy)
    routes.append(
        Route(
            DISCOVERY_PATH,
            endpoint=cors_middleware(partial(_discovery, policy=policy), ["GET", "OPTIONS"]),
            methods=["GET", "OPTIONS"],
        )
    )
    routes.append(
        Route(
            PROTECTED_RESOURCE_PATH,
            endpoint=cors_middleware(
                partial(_protected_resource, policy=policy), ["GET", "OPTIONS"]
            ),
            methods=["GET", "OPTIONS"],
        )
    )
    routes.append(
        Route(
            PROTECTED_RESOURCE_MCP_PATH,
            endpoint=cors_middleware(
                partial(_protected_resource, policy=policy), ["GET", "OPTIONS"]
            ),
            methods=["GET", "OPTIONS"],
        )
    )
    routes.append(
        Route(
            "/authorize",
            endpoint=_body_limited(request_response(handler.handle)),
            methods=["GET", "POST"],
        )
    )
    return routes


class OAuthApp:
    """The OAuth endpoints, in front of the app that serves the tools.

    `contract.json` → `oauth` and → `mcp.http_server.endpoints`: the
    discovery documents, the dynamic registration, the authorization form and
    the token endpoint. They live OUTSIDE the token gate — a client that has
    no token yet is exactly the client that has to reach them.
    """

    def __init__(self, app: object, routes: list[Route]) -> None:
        self.app = app
        self._routes = {route.path: route for route in routes}

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            route = self._routes.get(str(scope.get("path", "")))
            if route is not None and scope.get("method") in (route.methods or ()):
                await route.handle(scope, receive, send)
                return
        await self.app(scope, receive, send)  # ty: ignore[not-callable]


class OAuthTokenVerifier:
    """The token gate's question, in oauth mode: is this an access token?

    The shared secret is the authorization PASSWORD in this mode, not a
    bearer: it unlocks the form, and the token the form exchanges for is
    what the MCP route accepts.
    """

    def __init__(
        self, provider: McpOAuthProvider, policy: IssuerPolicy = DEFAULT_ISSUER_POLICY
    ) -> None:
        self._provider = provider
        self._policy = policy

    def accepts(self, presented: str | None, scope: Mapping[str, Any] | None = None) -> bool:
        """Is this a token of this server, issued for a resource it serves?

        A token is bound to a resource (RFC 8707), so the question is asked
        per request: a token issued for another resource is not accepted
        here.
        """
        return self._provider.accepts_access_token(presented, _scope_resources(scope, self._policy))


class OAuthServer:
    """The authorization server of the remote MCP server, and its routes."""

    def __init__(
        self,
        secret: str,
        *,
        policy: IssuerPolicy = DEFAULT_ISSUER_POLICY,
        provider: McpOAuthProvider | None = None,
    ) -> None:
        self.secret = secret
        self.policy = policy
        # A provider of its own: the lives of the credentials are long, and
        # a test that has to wait one out brings a shorter one.
        self.provider = provider or McpOAuthProvider(default_resource=_canonical_base(policy))
        self.routes = build_oauth_routes(self.provider, secret, policy)
