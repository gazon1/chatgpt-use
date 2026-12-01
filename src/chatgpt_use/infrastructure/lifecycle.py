"""The one owner of SIGTERM for the process: stop our children, then shut down.

Issue #36. A SIGTERM to the parent must not leave a `chrome-use` child driving
the shared browser with nobody watching. That is a policy about how the
*process* ends, so it belongs to the application lifecycle, not to a
subprocess adapter: a host that owns its own shutdown — a server, an MCP host,
anything embedded — has to keep it.

The order is the contract:

1. the signal cancels every run that owns a child;
2. each run stops and reaps the child it started (its own bounded cleanup);
3. and only then does the host's own shutdown semantics run: its SIGTERM
   handler if it has one, the default disposition otherwise — so the exit
   status still says why the process stopped.

A parent that is stopped in a way no code can observe — a POSIX SIGKILL, a
Windows `TerminateProcess` — leaves the child behind on every platform. This
layer does not narrow that boundary; it is the same statement as before.

A process that does not run this layer — a library user that never calls
`running()`, or a run in a thread that is not the main one — has no bridge:
the signal takes the default disposition and the child is left behind. That
is a documented, tested story (§1.2 of `docs/browser-ownership.md`), not a
silent gap: the adapter registers what it owns, and nothing here installs a
handler unless the lifecycle owner asks for one.

The registry belongs to the process, not to a run: a signal handler is
process-wide, so concurrent runs share one registration. A run that finishes
early gives nothing back while another run still owns a child, and the host's
shutdown runs once, when the last of them is done. (#15 grows this module into
the channel layer that owns the process lifecycle.)
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

__all__ = ["ShutdownCoordinator", "coordinator"]

#: A signal handler as `signal.getsignal` hands it out: `SIG_DFL`, `SIG_IGN`,
#: the callable a host installed, or `None` when nobody knows.
_Handler = Any


class ShutdownCoordinator:
    """Owns the process-wide SIGTERM disposition while runs own children.

    `running()` installs the handler and gives it back; `owning()` is what a
    run uses to say "a child of mine is alive, stop it first". Both are
    no-ops when this layer cannot take the disposition: on Windows, and in a
    thread that is not the main one, `signal.signal` is not available to us.
    """

    def __init__(self) -> None:
        self._tasks: list[asyncio.Task[Any] | None] = []
        #: Children whose creation outlasted the caller. They are still ours:
        #: the shutdown waits for them before it lets the host run.
        self._deferred: set[asyncio.Task[Any]] = set()
        self._previous: _Handler = None
        self._signalled: tuple[int, Any] | None = None
        self._installed = False
        self._finishing = False
        self._waiting: asyncio.Task[Any] | None = None

    def install(self) -> bool:
        """Take the SIGTERM disposition. Returns whether it is ours.

        The previous disposition is remembered and is what runs once the
        children are stopped: the host's own handler, or the default — never
        silently dropped.
        """
        if self._installed:
            return True
        if os.name == "nt" or threading.current_thread() is not threading.main_thread():
            # shortcut: a hard-killed Windows parent leaves the child behind
            # (TerminateProcess runs no handler), and `signal.signal` is main
            # thread only; upgrade when a Windows ownership mechanism exists
            return False
        try:
            previous = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, self._on_term)
        except (OSError, ValueError):
            return False
        self._previous = previous
        self._installed = True
        return True

    def uninstall(self) -> None:
        """Give the disposition back. The children are not touched.

        Refused while an abandoned creation is still ours: giving the
        disposition back would let the parent exit before that child is
        stopped, which is the outcome this layer exists to prevent. The
        caller that gives up on a frame gets a `close()` for the case where
        it cannot wait (see `_close_now`).
        """
        if not self._installed:
            return
        if self._deferred:
            # The host's work is over but a late child is not stopped yet:
            # the disposition has to stay ours until it is, or a second
            # SIGTERM would take the default route out from under it.
            return
        self._restore()
        self._signalled = None

    def defer(self, cleanup: asyncio.Task[Any]) -> None:
        """An abandoned creation is still ours: the shutdown waits for it.

        A run that gave up on a stalled creation returns on time, but the
        child that creation produces is still ours to stop (#38). The cleanup
        is registered here, so the host's shutdown does not run until it is
        done — otherwise the parent could exit and leave the child behind,
        which is the one outcome this whole layer exists to prevent.
        """
        self._deferred.add(cleanup)

        def done(task: asyncio.Task[Any]) -> None:
            self._deferred.discard(task)
            if not self._deferred:
                self._finish()

        cleanup.add_done_callback(done)

    def register(self, task: asyncio.Task[Any] | None) -> None:
        """A run owns a child: a SIGTERM has to reach it."""
        self._tasks.append(task)

    def unregister(self, task: asyncio.Task[Any] | None) -> None:
        """A run is done with its child. The last one out shuts the host down."""
        if task in self._tasks:
            self._tasks.remove(task)
        if not self._tasks:
            self._finish()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Hold the SIGTERM disposition for the length of the host's work.

        Async on purpose: the hold ends only after the abandoned cleanups are
        done. Giving the disposition back earlier would let the parent exit —
        and the event loop close — over a child that is still being created,
        which is the outcome this layer exists to prevent. `_drain` is bounded
        by the cleanup itself, so this cannot hang.
        """
        self.install()
        try:
            yield
        finally:
            await self._drain()
            self.uninstall()

    @contextmanager
    def owning(self, task: asyncio.Task[Any] | None) -> Iterator[None]:
        """Say that `task` owns a child, for the length of the `with` block.

        A run leaves this block only after it has stopped and reaped its
        child, which is what makes "the children are stopped before the
        host's shutdown runs" true rather than hopeful.
        """
        self.register(task)
        try:
            yield
        finally:
            self.unregister(task)

    def _on_term(self, signum: int, frame: Any) -> None:
        """A SIGTERM to the parent: cancel every run that owns a child.

        The handler does not stop anything itself: each run's cleanup is the
        one path that stops a child, and the host's shutdown waits for the
        last of them.
        """
        self._signalled = (signum, frame)
        for task in list(self._tasks):
            if task is not None:
                task.cancel()
        if not self._tasks:
            # Nobody owns a child: there is nothing to wait for, and the
            # signal must not be swallowed while the host's work goes on.
            self._finish()

    def _finish(self) -> None:
        """Every child is stopped: let the host's own shutdown run, once.

        "Every child" includes the ones a run gave up waiting for: a stalled
        creation that has not produced its child yet is still going to, and
        the host's shutdown has to wait for it. That wait is bounded by the
        cleanup itself (`_stop` is), so this cannot hang the shutdown.
        """
        if not self._installed or self._signalled is None:
            return
        if self._deferred:
            self._finish_after_deferred()
            return
        signum, frame = self._signalled
        self._signalled = None
        previous = self._previous
        self._restore()
        if previous is signal.SIG_IGN:
            # The host asked for the signal to be ignored: it is not ours to
            # turn into a death.
            return
        if callable(previous):
            previous(signum, frame)
            return
        self._die_of_the_signal()

    async def _drain(self) -> None:
        """Wait for every abandoned cleanup. Bounded by the cleanups.

        The last moment at which the loop is still alive: after this, the
        parent may exit. A cleanup that failed counts as done — its child was
        signalled, and a stuck cleanup must not hold the shutdown forever.
        """
        while self._deferred:
            await asyncio.wait(set(self._deferred))

    def _finish_after_deferred(self) -> None:
        """Let the shutdown run once the abandoned creations are stopped.

        Scheduled, not awaited: the caller that cancelled the run has to be
        able to return, and the signal handler has to return to the loop. The
        wait is shielded, so a cancellation landing here does not skip it.
        """
        if self._finishing:
            return
        self._finishing = True
        # The reference is kept: an unreferenced task can be collected while
        # it still has work to do, and this one stops a child.
        self._waiting = asyncio.get_running_loop().create_task(self._await_deferred())

    async def _await_deferred(self) -> None:
        """Wait for every abandoned creation to be stopped, then shut down."""
        try:
            while self._deferred:
                await asyncio.wait(set(self._deferred))
        finally:
            self._finishing = False
        self._finish()

    def _restore(self) -> None:
        """Put back what was there before this layer took over."""
        previous = self._previous
        self._previous = None
        self._installed = False
        if previous is not None:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGTERM, previous)

    @staticmethod
    def _die_of_the_signal() -> None:
        """Exit the way a host with no handler of its own exits: of the signal.

        The default disposition is restored first, so the status the parent
        leaves behind is the signal's — it still says why the process stopped.
        """
        with contextlib.suppress(OSError, ValueError):
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)


#: The coordinator of this process. One signal handler, one registry: a run
#: imports this and says what it owns (`owning`).
coordinator = ShutdownCoordinator()
