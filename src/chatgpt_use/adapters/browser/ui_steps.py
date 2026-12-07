"""The machinery of one UI operation: probe, press, read back, clean up.

Two flows work on the page's own controls -- the Project flow and the
rename flow -- and both need the same things: a read-only probe, a step
that hands a control to the browser, a check that the control was proved,
a second read after the press, and one deadline for all of it. That
machinery lives here; the flows keep their own steps and their own rules.

This is not a workflow engine. It has no scheduler, no state machine and
no knowledge of projects or titles: it knows how to ask the page a
question, how to let the browser press what the page proved, and how to
give the page back what the operation left behind.

One operation is one context. The state a step leaves on the page belongs
to the operation that made it: a second rename in the same tab starts
from nothing, and one flow's cleanup does not touch another's state. The
state on the page is namespaced by the operation's id, and so are the
names the operation leaves on the page -- its targets, its popups, its
rows.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ...domain.errors import AppError, ErrorKind
from .scripts import (
    MIN_BUDGET,
    BrowserAction,
    ScriptRunner,
    as_bool,
    as_mapping,
    as_text,
    left,
    read_budget,
    step_once,
)

__all__ = [
    "CLEANUP_BUDGET",
    "KeyPresser",
    "ScriptRenderer",
    "UiOperation",
    "UiSteps",
    "rethrow_fatal_browser_error",
]

#: Presses a key on the page, through the browser, in a given control.
KeyPresser = Callable[[str, float, str], Awaitable[None]]

#: Renders one page script for a step of an operation.
#:
#: The renderer gets the step, the id of the operation the step belongs
#: to, and the values the step takes: the operation's id is what tells
#: the page whose state the step may read and whose it may leave.
ScriptRenderer = Callable[[str, str, dict[str, str]], str]

#: The budget the cleanup of an operation gets.
#:
#: The cleanup is not part of the work of the operation: it is the
#: operation giving back what it left on the page. So it gets a budget of
#: its own -- a short one -- instead of what is left of the deadline.
#: An operation whose deadline is gone still has to take its markers
#: back: the state of an expired operation would otherwise stay in the
#: page's global object for as long as the tab lives, and every expired
#: operation would leave another entry and another set of markers there.
CLEANUP_BUDGET = 2.0

#: How many operations whose cleanup the page did not take are remembered.
#:
#: The list is never trimmed: an id that is dropped is a state the page
#: holds for as long as the tab lives, and nobody would ever name it
#: again. The limit is where the run stops asking the page to do
#: anything: the page holds the state of that many operations, and a run
#: that cannot get it back says so and asks for a page that is fresh.
STALE_LIMIT = 64

logger = logging.getLogger(__name__)


def rethrow_fatal_browser_error(exc: AppError) -> None:
    """Raise the browser errors that are not answers.

    A browser that timed out, and a browser whose process was cancelled,
    did not say anything about the page: the run asked and nobody
    answered. A caller that turned such an error into a soft answer --
    "the project is not there", "the membership is unknown" -- would be
    saying a fact it did not learn, and a cancelled run would look like a
    failed one.

    So the two are raised, and every other browser error stays soft: a
    page that cannot be read is a page that has nothing to say, and the
    flow decides what to do with that.
    """
    if exc.kind in (ErrorKind.timeout, ErrorKind.cancelled):
        raise exc


@dataclass
class UiOperation:
    """One UI operation: its own id, its own state on the page, its own deadline."""

    operation_id: str
    deadline: float
    run: ScriptRunner
    render: ScriptRenderer
    #: The browser presses the control a step chose.
    click: BrowserAction | None = None
    #: The browser presses a key, in a control a step chose.
    press: KeyPresser | None = None
    #: The operations that are over, and whose state the page still holds.
    stale: tuple[str, ...] = ()

    async def probe(self, step: str, read: bool = False, /, **cfg: str) -> dict[str, Any]:
        """One step of the operation, and what the page said about it.

        A read gets the read budget -- a moment even when the deadline is
        gone. A change gets what is left of the deadline, and gets nothing
        at all when there is nothing left: the page is not asked to do
        something after the run is over.

        A change is not started below the floor either. The browser cannot
        be asked for less than the floor -- it would be raised to it, and the
        change would run past the deadline it was given. What is left of a
        deadline that is nearly gone is not enough for a change, and the
        change is not started.
        """
        if read:
            timeout = read_budget(self.deadline)
        else:
            timeout = left(self.deadline)
            if timeout < MIN_BUDGET:
                return {}
        value = await self.run(self.render(step, self.operation_id, cfg), timeout)
        return as_mapping(value) or {}

    def target_proof(self, action: dict[str, Any], evidence: dict[str, Any]) -> str | None:
        """Why this control may not be pressed -- or None when it may.

        The page hands a control over with the proof of what it is. The
        proof has to be about THAT control: the same selector, a proven
        owner, a reason why the identification is trustworthy, and a
        control that is on the screen. A proof that names another
        control, a proof without an owner, or a selector of another
        operation is not a proof of this one -- and the browser presses
        nothing.

        The same rules hold for the click and for the Enter: both are
        mutations, and both are made on the page's own controls.
        """
        selector = as_text(action.get("selector"))
        if not selector:
            return "the action names no control"
        if not as_bool(evidence.get("found")):
            return "the control was not found"
        if not as_bool(evidence.get("unique")):
            return "the control was not unique"
        if not as_bool(evidence.get("visible")):
            return "the control is not on the screen"
        if not as_text(evidence.get("owner")):
            return "the control has no proven owner"
        if not as_text(evidence.get("why")):
            return "the control has no proof of identity"
        if as_text(evidence.get("selector")) != selector:
            return "the proof describes another control"
        if ("a" + self.operation_id + "-") not in selector:
            return "the control belongs to another operation"
        return None

    async def press_target(self, act: dict[str, Any], evidence: dict[str, Any]) -> bool:
        """Let the browser press the control the page chose.

        The page proved the control's identity; the browser decides whether
        it can be pressed at all. A browser that refuses -- the control is
        gone, covered, or has no size -- says so, and the step fails: a
        press that may have happened is never pressed a second time.

        The proof is checked here as well, not only in the page: a target
        whose identity was not proven is not pressed at all. A mutation
        without a proof of what it mutates is a mutation of the wrong
        object, and the browser cannot undo it. A control the page could
        not see is not pressed either, and neither is a control that would
        be pressed with less than the floor: the browser raises such a
        budget to the floor, and the press would land after the deadline.
        """
        if self.target_proof(act, evidence) is not None:
            return False
        selector = as_text(act.get("selector"))
        if not selector or self.click is None:
            return False
        budget = left(self.deadline)
        if budget < MIN_BUDGET:
            return False
        await self.click(selector, budget)
        return True

    async def run_step(self, step: str, expect: str | None = None, **cfg: str) -> bool:
        """One step of the flow, with the press and the read-back in it.

        A step that may change the page is not started when the deadline is
        gone, and the browser is not asked at all. A step that reports
        `wait` has touched nothing, so it is asked again; a step that fails
        outright is not asked again -- it may have clicked something, and a
        second click would do it twice.

        `expect` is the value the step had to put on the page. A step that
        set a value is only successful when the page holds exactly that
        value: a page that rewrote it in its own handler did not take it,
        and the next step must not press Create.
        """

        ok, _ = await self._step(step, expect, **cfg)
        return ok

    async def press_step(
        self, step: str, expect: str | None = None, **cfg: str
    ) -> tuple[bool, bool]:
        """One step of the flow, and whether it pressed anything.

        The first answer is whether the step succeeded; the second is
        whether the browser was asked to press a control. A step that
        pressed something may have changed the page, and the caller has
        to know: a press whose outcome nobody saw is not a step that may
        be done again.
        """

        return await self._step(step, expect, **cfg)

    async def _step(self, step: str, expect: str | None, **cfg: str) -> tuple[bool, bool]:
        """One step of the flow: the press, the read-back, and the answers."""
        pressed = False

        async def attempt() -> dict[str, Any]:
            nonlocal pressed
            data = await self.probe(step, False, **cfg)
            act = as_mapping(data.get("act"))
            if act is None:
                return data
            # The page found the control and handed it over. The browser
            # presses it, and the step is asked again: what it says now
            # is what the page shows after that press.
            evidence = as_mapping(data.get("evidence")) or {}
            if not await self.press_target(act, evidence):
                return {"ok": False, "error": "the browser could not press the control"}
            pressed = True
            return await self.probe(step, False, **cfg)

        def done(data: dict[str, Any]) -> bool:
            return bool(data.get("ok")) or not data.get("wait")

        data = await step_once(self.deadline, attempt, done)
        ok = bool(data.get("ok"))
        if ok and expect is not None:
            ok = as_text(data.get("value")) == expect
        return ok, pressed

    async def cleanup(self) -> bool:
        """Give back what the operation left on the page.

        The state, the marked controls and the named popups of THIS
        operation go; another operation's do not. A cleanup that fails is
        not a failed operation: the operation is over either way, and the
        next one starts from its own state.

        The cleanup is not a change of the page in the sense the steps
        are: it presses nothing, closes nothing and changes nothing the
        user can see. It only takes back the names THIS operation left,
        so it is asked even when the deadline is gone -- otherwise an
        expired operation would keep its entry in the page's global state
        and its markers on the elements for as long as the tab lives.

        It gets a budget of its own, and it is short: the cleanup of an
        operation may not outlive the run that asked for it. A browser
        that cannot answer leaves the markers where they are -- and the
        Python side holds no reference to them, so nothing leaks here.

        The operations that are OVER and whose state the page still holds
        are taken back as well: they are named, so nothing that may still
        be running is touched. The answer is whether the page took the
        state back: a cleanup that failed is not hidden, and the next
        operation tries again with the names of the ones left over.
        """
        try:
            await self.run(
                self.render(
                    "cleanup",
                    self.operation_id,
                    {"stale": ",".join(self.stale)},
                ),
                CLEANUP_BUDGET,
            )
        except Exception as exc:
            logger.debug(
                "the cleanup of operation %s did not reach the page: %s",
                self.operation_id,
                exc,
            )
            return False
        return True


class UiSteps:
    """The machinery the UI flows share.

    A flow takes the port that runs a script, the browser that presses a
    control, and -- for the rename -- the port that presses a key. What it
    does with them is its own business.
    """

    def __init__(
        self,
        run: ScriptRunner,
        render: ScriptRenderer,
        click: BrowserAction | None = None,
        press: KeyPresser | None = None,
    ) -> None:
        self._run = run
        self._render = render
        self._click = click
        self._press = press
        #: The operations that are over and whose state the page still
        #: holds: the cleanups that did not reach the page. The next
        #: operation names them, and the page takes them back.
        self._stale: list[str] = []

    @contextlib.asynccontextmanager
    async def operation(self, deadline: float) -> AsyncGenerator[UiOperation]:
        """One operation: its own id, its own state on the page.

        The operation gives back what it left behind when it ends, so the
        next operation in the same tab starts from nothing.

        The state of the operations that are over and that the page did
        not take back is never forgotten: the page still holds it, and
        only a name can make the page give it back. So when there is more
        of that state than the limit allows, the page is asked for it
        once -- and a page that still does not answer stops the run,
        because a run that piles more state onto a page that cannot be
        cleaned is not a run that finishes.
        """
        if len(self._stale) >= STALE_LIMIT and not await self._sweep(deadline):
            raise AppError(
                ErrorKind.error,
                f"the page holds the state of {len(self._stale)} operations whose cleanup "
                "did not reach it; reload the page and run again",
            )
        op = UiOperation(
            operation_id=uuid.uuid4().hex[:12],
            deadline=deadline,
            run=self._run,
            render=self._render,
            click=self._click,
            press=self._press,
            stale=tuple(self._stale),
        )
        try:
            yield op
        finally:
            if await op.cleanup():
                # The page took the state back -- this operation's, and the
                # ones that were left over.
                self._stale.clear()
            else:
                # The name is kept: the page still holds the state, and a
                # name that is dropped is a state nobody gives back.
                self._stale.append(op.operation_id)

    async def _sweep(self, deadline: float) -> bool:
        """Ask the page to take back the state of the operations that are over.

        Only the ones that are known to be over are named, so nothing that
        may still be running is touched. The answer is whether the page
        took them back: it did not, the names stay, and the run stops
        rather than piling more state onto a page that cannot be cleaned.
        """
        op = UiOperation(
            operation_id=uuid.uuid4().hex[:12],
            deadline=deadline,
            run=self._run,
            render=self._render,
            click=self._click,
            press=self._press,
            stale=tuple(self._stale),
        )
        if not await op.cleanup():
            return False
        self._stale.clear()
        return True
