"""The shutdown of the remote MCP server: the cleanup that always runs.

The server owns processes (the executor) and tasks (the lifecycle
registration). Both have to be released on EVERY path out of the serve: the
server stopped, the server failed, a call refused to end. A cleanup that is
skipped leaves a child behind, and a cleanup that replaces the real error
hides why the server stopped at all.

Everything here is the PUBLIC behaviour of `serve_http`: what it raises, what
it closes, and what it unregisters.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from chatgpt_use.adapters.mcp import remote
from chatgpt_use.adapters.mcp.remote import ToolCatalog
from chatgpt_use.adapters.tools.catalog import catalog_for_profile


class _FakeExecutor:
    """An executor that says whether it could stop what it owns."""

    def __init__(self, closes: bool = True) -> None:
        self.closes = closes
        self.closes_seen = 0

    def close(self) -> bool:
        self.closes_seen += 1
        return self.closes

    def execute(self, name: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        del name, arguments, kwargs
        raise AssertionError("no tool call is made in this test")


class _FakeActiveCalls:
    """The calls in flight: they are cancelled, and the drain may fail."""

    def __init__(self, drained: bool = True) -> None:
        self.drained = drained
        self.cancelled = 0

    def cancel_all(self) -> None:
        self.cancelled += 1

    async def drain(self, timeout: float) -> bool:
        del timeout
        return self.drained

    def add(self, cancelled: Any, task: Any) -> int | None:
        del cancelled, task
        return 1

    def remove(self, key: int) -> None:
        del key

    def pending(self) -> int:
        return 0


class _FakeServer:
    """A server that stops, or that fails."""

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error
        self.should_exit = False

    async def serve(self) -> None:
        if self.error is not None:
            raise self.error


class _RecordingRegistry:
    """The lifecycle registration, recorded."""

    def __init__(self) -> None:
        self.registered: list[Any] = []
        self.unregistered: list[Any] = []

    def register(self, task: Any) -> None:
        self.registered.append(task)

    def unregister(self, task: Any) -> None:
        self.unregistered.append(task)


def _catalog(tmp_path: Path, executor: _FakeExecutor) -> ToolCatalog:
    specs = tuple(catalog_for_profile("read-only"))
    return ToolCatalog(
        specs=specs,
        executor=executor,
        read_only=True,
        all_tool_names=frozenset(spec.name for spec in catalog_for_profile("full")),
    )


def _serve(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    server: _FakeServer,
    executor: _FakeExecutor,
    calls: _FakeActiveCalls,
    registry: _RecordingRegistry,
) -> None:
    """Serve with the parts that matter replaced, and wait for it to end."""
    monkeypatch.setattr(remote, "build_server", lambda *a, **k: server)
    monkeypatch.setattr(remote, "ActiveCalls", lambda: calls)
    asyncio.run(
        remote.serve_http(
            _catalog(tmp_path, executor),
            host="127.0.0.1",
            port=0,
            lifecycle=registry,
        )
    )


def test_the_executor_is_closed_even_when_the_drain_did_not_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A drain that did not finish does not skip the close of the executor.

    The executor is the thing that owns the children, so it is closed on
    every path; the shutdown says that the calls did not finish, and does
    not claim that the shutdown was clean.
    """
    executor = _FakeExecutor(closes=False)
    calls = _FakeActiveCalls(drained=False)
    registry = _RecordingRegistry()
    with pytest.raises(RuntimeError, match="did not finish"):
        _serve(
            monkeypatch,
            tmp_path,
            server=_FakeServer(),
            executor=executor,
            calls=calls,
            registry=registry,
        )
    assert executor.closes_seen == 1, "the executor was not closed"
    assert calls.cancelled == 1, "the calls in flight were not cancelled"
    assert registry.unregistered, "the task is still registered"


def test_a_close_that_could_not_stop_everything_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shutdown that could not stop a process does not say it succeeded."""
    executor = _FakeExecutor(closes=False)
    calls = _FakeActiveCalls(drained=True)
    registry = _RecordingRegistry()
    with pytest.raises(RuntimeError, match="could not stop all processes"):
        _serve(
            monkeypatch,
            tmp_path,
            server=_FakeServer(),
            executor=executor,
            calls=calls,
            registry=registry,
        )
    assert executor.closes_seen == 1
    assert registry.unregistered, "the task is still registered"


def test_the_error_that_stopped_the_server_is_not_hidden_by_the_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first failure is the one the caller is told about."""
    executor = _FakeExecutor(closes=False)
    calls = _FakeActiveCalls(drained=False)
    registry = _RecordingRegistry()
    with pytest.raises(RuntimeError, match="the server stopped"):
        _serve(
            monkeypatch,
            tmp_path,
            server=_FakeServer(error=RuntimeError("the server stopped")),
            executor=executor,
            calls=calls,
            registry=registry,
        )
    # The cleanup still ran, and the registration is still dropped.
    assert executor.closes_seen == 1
    assert registry.unregistered, "the task is still registered"


def test_a_clean_shutdown_reports_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A shutdown that worked says nothing and closes everything."""
    executor = _FakeExecutor(closes=True)
    calls = _FakeActiveCalls(drained=True)
    registry = _RecordingRegistry()
    _serve(
        monkeypatch,
        tmp_path,
        server=_FakeServer(),
        executor=executor,
        calls=calls,
        registry=registry,
    )
    assert executor.closes_seen == 1
    assert registry.registered, "the task was never registered"
    assert registry.unregistered, "the task is still registered"
