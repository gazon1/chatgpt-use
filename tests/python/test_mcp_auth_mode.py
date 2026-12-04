"""`mcp --auth-mode oauth` is refused: the remote server is token-only (#18).

The OAuth mode of the contract is not ported, but the flag is on the CLI
surface, so the port has to answer it. It answers by refusing to start the
server: serving the token-only server under an oauth flag would hand the
operator a server that answers every request without authentication, which is
the one thing that flag exists to prevent.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from typer.testing import CliRunner

from chatgpt_use import cli
from chatgpt_use.application.requests import McpRequest
from chatgpt_use.application.upgrade import UpgradePorts
from chatgpt_use.application.use_cases import PendingPortError, Ports, execute
from chatgpt_use.composition import Runtime
from chatgpt_use.domain.enums import AuthMode
from chatgpt_use.domain.errors import RequestStatus
from chatgpt_use.domain.models import CommandOutcome

runner = CliRunner()

#: The channel is never reached by the `mcp` command.
_CHANNEL = cast(Any, lambda _options, **_kw: None)


def _ports(server: Any) -> Ports:
    """The ports of a server that is wired, and nothing else."""
    return Ports(upgrade=cast(UpgradePorts, object()), server=server)


def test_the_oauth_mode_never_reaches_the_server() -> None:
    """The refusal happens before the server is asked to do anything."""
    started: list[Any] = []

    async def serve(request: Any) -> CommandOutcome:
        started.append(request)
        return CommandOutcome(status=RequestStatus.completed)

    with pytest.raises(PendingPortError) as refusal:
        asyncio.run(
            execute(
                McpRequest(auth_mode=AuthMode.oauth),
                channel=_CHANNEL,
                ports=_ports(serve),
            )
        )

    assert started == []
    assert "oauth" in str(refusal.value)
    assert "#18" in str(refusal.value)


def test_the_cli_refuses_the_oauth_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """`chatgpt-use mcp --auth-mode oauth` exits 1 and says why."""
    started: list[Any] = []

    async def serve(request: Any) -> CommandOutcome:
        started.append(request)
        raise AssertionError("the server must not start in oauth mode")

    runtime = Runtime(
        execute=lambda request: execute(request, channel=_CHANNEL, ports=_ports(serve))
    )
    monkeypatch.setattr(cli, "build_runtime", lambda: runtime)
    result = runner.invoke(cli.app, ["mcp", "--auth-mode", "oauth"])

    assert started == []
    assert result.exit_code == 1
    assert "oauth" in result.stderr
    assert "#18" in result.stderr
    assert result.stdout == ""
