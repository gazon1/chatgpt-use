"""The capture: the pipes, the writer of the payload, and the drain.

The runner puts the child's pipes AND the writer of the payload in ONE
selector, and the drain that reads the pipes afterwards has to tell them
apart: a pipe is read, and a writer is written to. These are the cases
where the two are told apart by their kind.
"""

from __future__ import annotations

import os
import selectors

import pytest

from process_kit import capture


class _Handle:
    """A descriptor, and the little that the capture asks of a stream."""

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def close(self) -> None:
        os.close(self._fd)


def _pipe_and_feeder() -> tuple[selectors.BaseSelector, capture.Pipe, capture.Feeder, int]:
    """A selector with a pipe to read and a writer to write to."""
    read_fd, write_fd = os.pipe()
    selector = selectors.DefaultSelector()
    pipe = capture.Pipe(_Handle(read_fd), None)
    feeder = capture.Feeder(_Handle(write_fd), b"the payload")
    selector.register(pipe.fd, selectors.EVENT_READ, pipe)
    selector.register(feeder.fd, selectors.EVENT_WRITE, feeder)
    return selector, pipe, feeder, write_fd


def test_the_drain_reads_pipes_and_never_the_writer() -> None:
    """The drain takes the events by KIND, and a writer is not a pipe.

    The writer of the payload is in the same selector as the pipes, and it
    is writable - so the drain sees its event. A writer has a `write` and
    no `read`, and a drain that served it would end in an AttributeError
    instead of the answer the run promised.

    So the event of the writer is left alone, the pipe is read, and the
    drain says what it found: the pipe is not at EOF, because the write end
    is still open.
    """
    selector, pipe, _feeder, write_fd = _pipe_and_feeder()
    try:
        os.write(write_fd, b"x")
        complete = capture.drain(selector, [pipe], 0.05)
        assert complete is False, "a pipe with an open write end is not at EOF"
        assert pipe.data() == b"x", "the drain did not read the pipe"
    finally:
        selector.close()
        os.close(pipe.fd)
        os.close(write_fd)


def test_serving_something_that_is_not_a_pipe_leaves_it_alone() -> None:
    """Only a pipe is served: the rest is not read, and not unregistered.

    The drain is a reader of pipes, and the writer is not one of them: so
    the writer is left exactly where it was - in the selector, and open.
    """
    selector, _pipe, feeder, _write_fd = _pipe_and_feeder()
    try:
        key = selector.get_key(feeder.fd)
        capture.serve(selector, key)
        assert selector.get_key(feeder.fd) is not None, "the writer was taken out of the loop"
        assert feeder.done is False, "the writer was served as if it were a pipe"
    finally:
        selector.close()
        os.close(feeder.fd)


def test_a_pipe_that_reached_its_end_leaves_the_loop() -> None:
    """A pipe at EOF stays readable for ever, so it leaves the loop."""
    selector, pipe, _feeder, write_fd = _pipe_and_feeder()
    try:
        os.write(write_fd, b"x")
        os.close(write_fd)
        assert capture.drain(selector, [pipe], 0.05) is True
        with pytest.raises(KeyError):
            selector.get_key(pipe.fd)
    finally:
        selector.close()
        os.close(pipe.fd)


def test_a_drain_without_a_selector_has_nothing_to_read() -> None:
    """A selector that could not be made is no selector at all."""
    assert capture.drain(None, [], 0.0) is True


def test_the_pipe_keeps_at_most_its_cap() -> None:
    """The cap is applied WHILE the pipe is read."""
    read_fd, write_fd = os.pipe()
    pipe = capture.Pipe(_Handle(read_fd), 4)
    try:
        os.write(write_fd, b"0123456789")
        pipe.read()
        assert pipe.data() == b"0123"
        assert pipe.capped is True
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_the_writer_writes_what_it_can_and_gives_the_loop_its_turn_back() -> None:
    """The writer takes ONE chunk, and the deadline is looked at between them."""
    read_fd, write_fd = os.pipe()
    feeder = capture.Feeder(_Handle(write_fd), b"the payload")
    try:
        feeder.write()
        assert os.read(read_fd, 1024) == b"the payload"
        assert feeder.done is True
    finally:
        os.close(read_fd)


def test_a_closed_pipe_is_a_failed_pipe_and_not_an_empty_one() -> None:
    """A READ ERROR is not a cap and not an EOF."""
    read_fd, write_fd = os.pipe()
    pipe = capture.Pipe(_Handle(read_fd), None)
    os.close(write_fd)
    os.close(read_fd)
    pipe.read()
    assert pipe.failed is True
    assert pipe.eof is False
    assert pipe.done is True
