"""The captured output: the pipes, the reader, and the writer.

The capture is ONE THREAD'S WORK. The runner multiplexes the child's pipes
with `selectors.DefaultSelector` instead of running a reader thread and a
writer thread per stream. A thread per pipe is the obvious way to write
this, and it is why a thread-based runner needs a watchdog for its own
watchdog: a writer blocked on a pipe nobody reads cannot be stopped, only
waited for, and a reader blocked on a pipe a descendant holds open cannot
be joined either. One loop owns the descriptors, so there is nothing to
leak: when `run` returns, every descriptor is closed and no thread
outlives the call.

This module is that half of the runner, and nothing else: the pipes, the
payload writer, the byte cap, and the bounded drain. It does not know what
a process is, and it does not know how a run ends - the lifecycle does
that, and it is in `lifecycle.py`.
"""

from __future__ import annotations

import contextlib
import os
import selectors
import subprocess
import time
from typing import Any

__all__ = [
    "CHUNK",
    "Feeder",
    "Pipe",
    "close_streams",
    "drain",
    "serve",
    "unregister",
]

#: How many bytes one read asks for.
CHUNK = 65536


def serve(selector: selectors.BaseSelector, key: selectors.SelectorKey) -> None:
    """Take what a pipe has, and let it go when it has nothing more.

    A pipe at EOF stays readable for ever, so it is taken OUT of the loop
    once it is done: a descriptor that always says "readable" would spin
    the loop while the rest of the run is waiting for something else.

    ONLY A PIPE IS SERVED HERE. The selector carries the writer of the
    payload as well, and a writer is not a reader: it has a `write`, and no
    `read` to call. So the kind of the owner is checked, and anything that
    is not a pipe is left alone - the drain reads pipes, and only pipes.
    """
    pipe = key.data
    if not isinstance(pipe, Pipe):
        return
    pipe.read()
    if pipe.done:
        unregister(selector, pipe.fd)


def unregister(selector: selectors.BaseSelector, fd: int) -> None:
    """Take a descriptor out of the loop; it is closed by its owner."""
    with contextlib.suppress(KeyError, OSError, ValueError):
        selector.unregister(fd)


def close_streams(proc: subprocess.Popen[Any]) -> None:
    """Close every pipe the run opened.

    The pipes are closed by the objects that own them, so a descriptor is
    closed exactly once, and none of them is left open when the answer is
    returned.
    """
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            with contextlib.suppress(OSError, ValueError):
                stream.close()


def drain(selector: selectors.BaseSelector | None, pipes: list[Pipe], seconds: float) -> bool:
    """Read the pipes for `seconds`. True when every one of them reached EOF.

    A pipe that a descendant holds open never reaches EOF, and the wait has
    to end at some moment: that is what turns "waits for ever" into "waits
    a moment".

    A selector that could not be made is no selector at all: there is no
    loop to read with, and there are no pipes to read - the pipes are made
    after the selector - so the capture is empty and there is nothing to
    wait for.

    THE DRAIN READS PIPES, AND ONLY PIPES. The selector the runner built
    carries the writer of the payload too, and a writer has no `read` to
    call: so the events are taken by kind, and an event that belongs to
    something else is not served here. The writer is out of the loop before
    the drain begins - the runner closes it on the way out of the wait - and
    this is the second half of that: the drain does not depend on it.
    """
    if selector is None:
        return not pipes
    stop = time.monotonic() + seconds
    while True:
        if all(pipe.done for pipe in pipes):
            break
        remaining = max(0.0, stop - time.monotonic())
        for key, _mask in selector.select(remaining):
            if isinstance(key.data, Pipe):
                serve(selector, key)
        if remaining <= 0:
            break
    return all(pipe.eof for pipe in pipes)


class Pipe:
    """One captured pipe: read it without blocking, keep at most the cap.

    The cap is applied WHILE the pipe is read: the reader keeps draining
    what does not fit, so a child that writes more than the cap is not
    blocked on a full pipe and the run's memory stays bounded by the cap.
    """

    def __init__(self, stream: Any, cap: int | None) -> None:
        self._stream = stream
        self._fd = stream.fileno()
        # Non-blocking, so a read never waits for a writer that will not come.
        os.set_blocking(self._fd, False)
        self._cap = cap
        self._chunks: list[bytes] = []
        self.size = 0
        self.capped = False
        self.failed = False
        self.eof = False

    @property
    def fd(self) -> int:
        return self._fd

    @property
    def done(self) -> bool:
        """Nothing more will come from this pipe."""
        return self.eof or self.failed

    def read(self) -> None:
        """Take whatever is waiting, without ever blocking."""
        try:
            chunk = read_chunk(self._fd)
        except OSError:
            # A READ ERROR is not a cap and not an EOF: the pipe failed under
            # us. The capture is incomplete because of that, and never
            # because a limit was reached.
            self.failed = True
            return
        if chunk is None:
            return
        if not chunk:
            self.eof = True
            return
        self._keep(chunk)

    def _keep(self, chunk: bytes) -> None:
        if self._cap is None:
            self._chunks.append(chunk)
            self.size += len(chunk)
            return
        room = self._cap - self.size
        if room <= 0:
            self.capped = True
            return
        self._chunks.append(chunk[:room])
        self.size += min(len(chunk), room)
        if len(chunk) > room:
            self.capped = True

    def data(self) -> bytes:
        """The bytes that were kept."""
        return b"".join(self._chunks)


class Feeder:
    """Write the payload to the child's stdin, without blocking the loop.

    The write is part of the same loop that reads the output, so a child
    that reads late cannot deadlock the run, and a child that never reads
    cannot leave a thread behind: the loop simply stops writing when the
    child is gone.
    """

    def __init__(self, stream: Any, payload: bytes) -> None:
        self._stream = stream
        self._fd = stream.fileno()
        os.set_blocking(self._fd, False)
        self._payload = payload
        self._offset = 0
        self.done = False

    @property
    def fd(self) -> int:
        return self._fd

    def write(self) -> None:
        """Write ONE chunk of the payload, and give the loop its turn back.

        One chunk, and not the whole payload: a child that reads the payload
        as fast as it arrives would otherwise keep the runner inside this
        call for the whole transfer, and the deadline and the cancel flag
        are looked at BETWEEN the chunks - in the loop, and not here. A run
        that used up its budget must be able to end it.
        """
        if self.done:
            return
        if self._offset >= len(self._payload):
            self.done = True
            return
        try:
            written = write_chunk(self._fd, self._payload[self._offset : self._offset + CHUNK])
        except BlockingIOError:
            # The pipe is full: the child will read it, and the loop comes
            # back when the pipe is writable again.
            return
        except OSError:
            # The child is gone and will never read it: its choice, and
            # not a reason to fail the run.
            self.done = True
            return
        self._offset += written
        if self._offset >= len(self._payload):
            self.done = True

    def close(self) -> None:
        """Close the write end, so the child sees the end of the payload."""
        with contextlib.suppress(OSError, ValueError):
            self._stream.close()


def read_chunk(fd: int) -> bytes | None:
    """Read once. `None` when nothing was ready, empty at EOF.

    An operating-system refusal is raised, not swallowed: the caller has to
    tell a failed pipe from an empty one.
    """
    try:
        return os.read(fd, CHUNK)
    except BlockingIOError:
        return None


def write_chunk(fd: int, data: bytes) -> int:
    """Write once. The refusals are raised, not swallowed.

    A full pipe and a broken one are different facts, and the caller has to
    tell them apart: the first is a child that is slow, the second is a
    child that is gone.
    """
    return os.write(fd, data)
