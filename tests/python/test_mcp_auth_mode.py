"""
`mcp --auth-mode oauth` reaches the server: the mode is served, not ignored.

The flag exists to change the AUTHENTICATION, so the port has to honour it.
The request carries the mode, the composition root turns it into the OAuth
server, and the mode that cannot be served without a secret refuses to start
instead of answering with the token-only server under an oauth flag.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from typer.testing import CliRunner

from chatgpt_use import cli
from chatgpt_use.adapters.mcp import remote
from chatgpt_use.adapters.mcp.oauth import OAuthServer
from chatgpt_use.application.requests import McpRequest
from chatgpt_use.application.upgrade import UpgradePorts
from chatgpt_use.application.use_cases import McpServerPort, Ports, execute
from chatgpt_use.domain.enums import AuthMode
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.models import CommandOutcome

runner = CliRunner()

#: The channel is never reached by the `mcp` command.
_CHANNEL = cast(Any, lambda _options, **_kw: None)


def _ports(server: Any) -> Ports:
    """The ports of a server that is wired, and nothing else."""
    return Ports(upgrade=cast(UpgradePorts, object()), mcp=McpServerPort(server=server))


def test_the_oauth_mode_reaches_the_server() -> None:
    """The mode is the request's, and the server is asked with it."""
    started: list[Any] = []

    async def serve(request: Any) -> CommandOutcome:
        started.append(request)
        return CommandOutcome(status=RequestStatus.completed)

    outcome = asyncio.run(
        execute(
            McpRequest(auth_mode=AuthMode.oauth),
            channel=_CHANNEL,
            ports=_ports(serve),
        )
    )

    assert outcome.status is RequestStatus.completed
    assert [request.auth_mode for request in started] == [AuthMode.oauth]


def test_the_oauth_mode_serves_the_oauth_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The composition root builds the OAuth server, not the token-only one."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHATGPT_USE_NO_UPDATE_CHECK", "1")
    served: dict[str, Any] = {}

    async def serve(catalog: Any, **kwargs: Any) -> None:
        served.update(kwargs)

    monkeypatch.setattr(remote, "run", serve)
    result = runner.invoke(cli.app, ["mcp", "--auth-mode", "oauth", "--token", "the-shared-secret"])

    assert result.exit_code == 0, result.stderr
    assert isinstance(served.get("oauth"), OAuthServer)


def test_the_oauth_mode_without_a_secret_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """Without the shared secret the form would be unlocked by anyone."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CHATGPT_USE_NO_UPDATE_CHECK", "1")
    started: list[Any] = []

    async def serve(catalog: Any, **kwargs: Any) -> None:
        started.append(kwargs)

    monkeypatch.setattr(remote, "run", serve)
    result = runner.invoke(cli.app, ["mcp", "--auth-mode", "oauth"])

    assert started == []
    assert result.exit_code == 1
    assert "shared secret" in result.stderr
    assert result.stdout == ""
