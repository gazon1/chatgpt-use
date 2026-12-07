"""The findings of the twelfth review round.

Offline, and about the three things the round named:

- a composer that holds something ELSE is not a cleared composer: only an
  empty composer says that the page took the message out, and a changed
  one says nothing at all;
- a collection of conversations is named by its label, its test id OR its
  id -- the page names a container in three ways, and the collection is
  recognized in all of them;
- the diagnostic callback of a write must not own the completion of that
  write: a warning that fails must not hold the name lock for good.
"""

from __future__ import annotations

import asyncio

import pytest

from chatgpt_use.application.use_cases import (
    _save_in_background,
    _Saved,
    _saved_or_failed,
    _Writes,
)
from chatgpt_use.domain.errors import AppError, RequestStatus, Submitted
from chatgpt_use.domain.models import CommandOutcome
from test_turn_state_machine import FakePage, _runner


class ChangedComposer(FakePage):
    """A page whose composer holds something else after our press.

    The composer was CHANGED, not emptied: our message is not there any
    more, and something else is. The observation cannot say that our press
    took our message out of it.
    """

    def __init__(self, composer_text: str) -> None:
        super().__init__()
        self.composer_text = composer_text

    def _submit(self) -> None:
        super()._submit()
        # Somebody else changed the composer right after our press.
        self.text = self.composer_text


def test_a_changed_composer_is_not_a_cleared_composer() -> None:
    """A composer that holds something else says nothing about the press.

    The turn that appeared holds our prompt, and the composer holds a
    different text: our message was CHANGED, not taken. The page cannot
    say that our press put the turn there, so the submit is unknown -- and
    the prompt is not sent a second time to find out (review, round
    twelve).
    """
    page = ChangedComposer("somebody else's text")
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert "cannot be confirmed" in caught.value.message
    assert page.prompts_sent == 1


def test_a_partly_changed_message_is_not_a_cleared_composer() -> None:
    """One character more is not our message, and not an empty composer.

    The composer holds the message with a character added. The page did not
    take our message out of the composer -- it changed it -- so the
    observation says nothing and the submit stays unknown (review, round
    twelve).
    """
    page = ChangedComposer("hello!")
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    with pytest.raises(AppError) as caught:
        asyncio.run(runner.run("hello", budget=30.0))

    assert caught.value.submitted is Submitted.unknown
    assert page.prompts_sent == 1


def test_an_empty_composer_after_the_submit_is_the_receipt() -> None:
    """An EMPTY composer is the reading that says the submit landed.

    The page took the message out of the composer, the turn holds it, and
    the two together say that our press put it there (review, round
    twelve).
    """
    page = FakePage()
    runner = _runner(page, submit_windows=(0.05, 0.05, 0.05))

    reply = asyncio.run(runner.run("hello", budget=30.0))

    assert reply == "the reply"
    assert runner.submitted is True
    assert page.text == ""
    assert page.prompts_sent == 1


# -- the write of the id, and the warning it says -------------------------


class Failing:
    """A named conversation whose write fails."""

    def load(self) -> None:
        return None

    def ensure(self, conversation_id: str) -> None:
        raise OSError("the disk said no")


def test_a_warning_that_fails_does_not_strand_the_write() -> None:
    """A warning that fails must not keep the write from being over.

    The write said what it said; the warning about it is a diagnostic, and
    a diagnostic that fails (a broken stderr, say) must not leave the
    write waiting for ever. The write is over, its error is the error of
    the write, and the outcome reports it (review, round twelve).
    """

    async def run() -> None:
        def broken_warning(error: Exception) -> None:
            raise RuntimeError(f"the stderr said no: {error}")

        writes = _Writes()
        write = _save_in_background(Failing(), "c-1", broken_warning)
        writes.add(write)
        saved = _Saved()
        saved.writes = writes
        outcome = CommandOutcome(status=RequestStatus.completed, text="the reply")

        def broken_say(_line: str) -> None:
            raise RuntimeError("the stderr said no")

        failed = await _saved_or_failed(outcome, Failing(), saved, "the name", broken_say)

        assert write.done(), "the write never finished"
        assert isinstance(write.error, OSError)
        assert failed.status is RequestStatus.failed
        assert failed.error is not None
        assert "could not be saved" in failed.error.message

    asyncio.run(run())


def test_a_write_whose_warning_fails_is_waited_for() -> None:
    """The wait for the write ends, whatever the warning did."""

    async def run() -> None:
        def broken_warning(error: Exception) -> None:
            raise RuntimeError("the stderr said no")

        writes = _Writes()
        writes.add(_save_in_background(Failing(), "c-1", broken_warning))
        await asyncio.wait_for(writes.wait(), timeout=5.0)

    asyncio.run(run())
