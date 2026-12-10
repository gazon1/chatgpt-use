"""The lifecycle of a child: one order, one cleanup, one finalizer.

Everything that happens to a child AFTER it was started lives here: it is
stopped the way the strategy promised, its output is drained, the group it
leads is settled, and the leader is reaped last - while its number, and
the group it leads, are still ours.

THE ORDER IS THE CONTRACT, and there is ONE order. A normal exit, a
timeout, a cancellation, a byte cap, a pipe that failed under the reader
and an exception on the way out all end in the SAME cleanup, in the SAME
sequence. A second cleanup would be a second order to keep in step, and the
two would drift apart the first time one of them grew a stage.

THE CLEANUP HAS ONE DEADLINE. The stages do not each carry a window of
their own that they may spend on top of the others: the phase has one
monotonic deadline, every stage inside it is given what is LEFT of it, and
the cleanup as a whole cannot take longer than the bound the package
documents. A stage that added a window of its own would push the answer
past that bound without anybody noticing.

THE BACKEND ANSWERS THE QUESTIONS ABOUT THE OPERATING SYSTEM, and this
module DECIDES. Whether the leader is still ours, whether the group still
holds something that runs, whether a signal was refused: those are facts
about the host, and the backend is where they are asked. What those facts
MEAN for the run - whether the group may be left alone, whether the handle
comes back, whether the leader is reaped - is decided here, and in one
place.
"""

from __future__ import annotations

import enum
import os
import subprocess
import sys
import time
from typing import Any

from . import backend, capture
from .budgets import BUDGETS
from .capture import Pipe
from .result import HandleState, LeftRunning
from .supervision import OwnedProcessGroup, ProcessPolicy

__all__ = [
    "Reaped",
    "decode",
    "exit_status",
    "grace",
    "group_settled",
    "group_stopped",
    "hand_back",
    "kill_group",
    "now",
    "reap",
    "reap_leader",
    "recover",
    "rest_grace",
    "settle",
    "still_running",
    "stop",
    "stop_and_reap",
    "stop_the_rest",
    "stopped_now",
    "take_status",
    "wait_ended",
    "wait_gone",
]

#: How long the runner waits between two looks at the members of the group.
#: The look is a walk of `/proc`, so it is not made every millisecond.
GROUP_TICK = 0.01

#: The word CPython uses for a child that is DEAD and whose status is not
#: known: `Popen.__del__` leaves the status alone when it is set, and warns
#: about a child that is still running when it is not. A child that somebody
#: else reaped is dead - the runner just cannot say how it ended - and it
#: must not be left looking like a child that is still running.
DEAD = sys.maxsize


class Reaped(enum.Enum):
    """How the child went away, and what that leaves the library holding.

    The three are three different facts, and the difference between the
    first two is the whole ownership model of this package:

    - `OURS` - the child is gone and WE reaped it: its status is ours, and
      its number is ours to release.
    - `LOST` - the child is gone and SOMEBODY ELSE reaped it: the status
      is not ours to know, and the ownership of its number is lost with
      it - the group it led may be another group's by now.
    - `RUNNING` - the child is still there, and it is the caller's.

    A child that is gone is a child that does not run any more, whichever
    of the two it is - but only the first one says that the library may
    release the number. So `LOST` is never read as a cleanup that
    finished, and never as a group that was stopped: the two facts are
    kept apart, and a caller that has to know asks about the group itself.
    """

    OURS = "ours"
    LOST = "lost"
    RUNNING = "running"


def now() -> float:
    """The clock every deadline is measured against.

    One function, so a test can put the deadline and the child's exit in a
    known order instead of hoping the scheduler does it for them.
    """
    return time.monotonic()


def remaining(deadline: float) -> float:
    """How much of the phase is left, and never less than nothing."""
    return max(0.0, deadline - now())


def group_stopped(proc: subprocess.Popen[Any], window: float) -> bool:
    """Is the owned group STOPPED - and is that an answer we may give?

    The stop of the group says that the signal went out; it does not say
    that every member took it - a member that changed its credentials
    refuses the signal of the user that started it - and the end of the
    leader says nothing about the members that stayed in the group at all.
    So the group is asked about APART, and the answer decides whether the
    group may be left alone or whether it has to be handed back.

    The wait is BOUNDED: a member that cannot be signalled does not end,
    and a wait that could run for ever is not a wait.

    THE ANSWER IS TAKEN TWICE, because the look is a SNAPSHOT. The members
    are read out of `/proc`, and a member that forks WHILE the snapshot is
    taken leaves a child the snapshot cannot see: a new pid lands in the
    middle of the range, and the walk has already passed it. So a group
    that looks empty is asked about AGAIN, a tick later, and only TWO looks
    in a row that find nothing running make the group empty. A member that
    forked between the two looks is found by the second one - and a child
    that is not running any more is not a survivor, so the second look
    answers about what is left.

    AND THE GROUP IS HARD STOPPED BETWEEN THE TWO LOOKS, which is what
    makes the second look worth taking. Two looks are not a proof either:
    the member that forks while the SECOND look is taken leaves a child
    that look cannot see as well. The hard stop that follows a look catches
    the child the look could not see - it is killed before the next look
    has to find it - so a member that forks while the look is taken cannot
    leave a child behind. The group is asked about, stopped hard, asked
    about again, and only two looks in a row that find nothing running,
    with a hard stop between them, make the group stopped.

    A LOOK THAT COULD NOT BE READ IS NOT AN EMPTY LOOK. The members are
    found in `/proc`, and an entry this process may not read - another
    user, a host with `hidepid` - cannot be ruled out: it is not proof
    that the group is empty, and the group is then NOT reported as
    stopped. The handle comes back to the caller instead, and the caller
    may stop the group itself.

    The hard stop goes out only while the OWNERSHIP can be proved: a
    leader we cannot ask about is a leader whose number may be somebody
    else's by now, and the group is then left alone - and it is not called
    stopped either. A lost ownership is not a cleanup that finished.

    AND A HARD STOP THAT DID NOT GO OUT IS NOT A STOPPED GROUP. The hard
    stop is refused when the ownership cannot be proved or when the signal
    is refused, and the two empty looks that follow do not take that away:
    a look is a snapshot, and a member that forked while it was taken is
    not in it. So a group whose hard stop was refused is not reported as
    stopped, and the handle comes back to the caller.

    A look that found a member is not remembered: the group is asked about
    until it looks empty twice, and the answer is not given while the
    window lasts.
    """
    stop = now() + window
    empty = False
    stopped = False
    while True:
        if not backend.ours(proc):
            # The ownership is LOST: the group may be another group's by
            # now, so it is not reached for, and it is not called stopped.
            return False
        state = backend.group_state(proc, stop)
        if state is backend.GroupState.ALIVE:
            # Something is still running in the group: the answer is not
            # given, and the next look has to find the group empty twice.
            empty = False
        elif state is backend.GroupState.UNKNOWN:
            # The members could not be looked for, or one of them could not
            # be read: the group is NOT confirmed empty, and nobody is told
            # that a group nobody could look at was stopped.
            return False
        elif empty:
            # Two looks in a row found nothing running: the group is empty.
            return True
        else:
            # The first look found nothing: it is asked again, because the
            # look is a snapshot and a snapshot can miss a member that
            # forked while it was taken.
            empty = True
        if not stopped:
            # The HARD STOP between the two looks is what catches the child
            # a look could not see: it is killed here, before the next look
            # has to find it. It goes out ONCE - the group is stopped, and
            # stopping it again says nothing that the first one did not.
            if not kill_group(proc, 0.0):
                # The HARD STOP WAS NOT DELIVERED: the ownership could not
                # be proved, or the signal was refused. Either way the group
                # may still hold a member that runs, and two empty looks do
                # not take that away: the looks are snapshots, and a member
                # that forked while one of them was taken is not in it. So
                # the group is NOT called stopped, and the handle comes back
                # to the caller - who may stop the group itself.
                return False
            stopped = True
        if now() >= stop:
            # The window is over, and the group was NOT seen empty twice: it
            # is not confirmed empty, and it is not called empty.
            return False
        time.sleep(GROUP_TICK)


def group_settled(proc: subprocess.Popen[Any], policy: ProcessPolicy, deadline: float) -> bool:
    """Is the group this run owns STOPPED, and is that ours to say?

    The direct-child strategy owns no group, so the question is not asked
    at all: there is nothing to ask about, and a descendant that the direct
    child strategy leaves alone is a documented limit, not a group that
    outlived the run. The group strategy asks it, and the answer is the
    group's and not the leader's: the group is confirmed empty - with a
    hard stop between the two looks - or it is not stopped, and the caller
    keeps the handle.
    """
    if not isinstance(policy.strategy, OwnedProcessGroup):
        return True
    return group_stopped(proc, min(BUDGETS.reap, remaining(deadline)))


def stopped_now(proc: subprocess.Popen[Any], policy: ProcessPolicy, window: float) -> bool:
    """Is the owned group STOPPED now - the leader ended AND nothing runs in it?

    The handle that came back from the first attempt may be STALE: the
    second attempt reached the group, and the group may be stopped now. The
    two facts are asked apart: the leader has to have ENDED - without being
    reaped, because its number is what the group is identified by - and the
    group must hold nothing that RUNS.

    The window is the one the cleanup has left: a group that was never
    asked about still has the reap window, and a group that WAS asked about
    has none. So the question is asked inside the bound the library
    promises, and never outside it.
    """
    if window <= 0.0 or not isinstance(policy.strategy, OwnedProcessGroup):
        return False
    half = window / 2
    if not wait_ended(proc, half):
        # The leader has not ended, or the ownership of it is lost: the
        # group cannot be said to be stopped.
        return False
    return group_stopped(proc, max(0.0, window - half))


def stop(proc: subprocess.Popen[Any], strategy: object, deadline: float) -> bool:
    """Stop the child the way the strategy promised.

    The group strategy signals the OWNED group - the child leads a session it
    was given for exactly this - and falls back to the single process when
    the group is already gone. The direct-child strategy signals the direct
    child ONLY: `killpg` is never called, because a group it did not create
    belongs to somebody else.

    The owned group gets the strategy's grace, and the grace is the GROUP's:
    the window belongs to the members that are still working, and the leader
    ending in the first millisecond does not shorten it. What is LEFT of
    the cleanup deadline is what the grace may spend.

    It says whether the TARGET was REACHED: the group for the group
    strategy, the child for the direct child. The answer is about THAT and
    not about the leader: a leader that ended is not a group that ended,
    and a leader that is gone says nothing about the members that are still
    working in the group it led.
    """
    if isinstance(strategy, OwnedProcessGroup):
        return kill_group(proc, min(BUDGETS.terminate_grace, remaining(deadline)))
    return backend.stop_child(proc)


def kill_group(proc: subprocess.Popen[Any], grace: float) -> bool:
    """Kill the group this invocation owns, and only that one.

    The group is the child's own: it was given a fresh session for exactly
    this reason, so the group id is the child's pid. And the group id is
    the child's pid only while the child is still OURS: an unreaped leader
    keeps its number, and the group it leads with it. So the ownership is
    PROVED before the signal goes out, and a leader we cannot ask about is
    a leader whose number may be somebody else's by now - the group is then
    left alone, because reaching for it could stop a stranger's processes.

    A descendant that stayed in the group dies with it; one that left it on
    its own is not reached, because a group kill is not a containment
    mechanism.

    The group is asked to END FIRST and killed after the grace, so a child
    that can shut itself down cleanly is allowed to. The grace is bounded,
    so the escalation cannot run for ever.

    The grace is the GROUP's window and not the leader's: the whole window
    passes, whatever the leader does, because the descendant that is shutting
    itself down is what the grace is for. A grace of zero is the hard stop.

    It says whether the GROUP was reached: False when the ownership could
    not be proved or the signal was refused, and the group may still hold
    processes. The answer is what decides whether the group may be left
    alone or whether it has to be handed back to the caller.
    """
    return backend.stop_group(proc, grace)


def still_running(proc: subprocess.Popen[Any]) -> bool:
    """Is the child still alive? The question is asked without reaping it.

    A child that somebody ELSE reaped does not run any more - it is gone,
    and the number it had is not ours to ask about. A child that ENDED does
    not run any more either. A child whose question FAILED may be running,
    and the answer says that: the child is still the holder's, and nobody is
    told that it is gone.
    """
    return backend.state(proc) in (backend.ChildState.RUNNING, backend.ChildState.UNKNOWN)


def hand_back(proc: subprocess.Popen[Any], strategy: object) -> LeftRunning:
    """What is still running, and the caller's now.

    The handle is the invocation's ownership of what it could not stop: the
    child, or the GROUP that outlived it. A leader that has ended is not a
    group that has ended, and the handle says which of the two it stands
    for - so a caller knows whether it has a process to end or a group to
    settle.

    THE STATE OF THE HANDLE IS ONE FACT, and not two flags that may
    contradict each other: the leader runs, the leader ended and the group
    is what is left, the ownership was lost, or the library reaped it. A
    handle that says the ownership was lost may NOT be signalled again: the
    number may be somebody else's by now.
    """
    child = backend.state(proc)
    if child is backend.ChildState.LOST:
        # Somebody else reaped the leader: it is gone, and the process is
        # told so, so that it does not leave a warning about a child that
        # is still running behind it.
        if proc.returncode is None:
            proc.returncode = DEAD
        return LeftRunning(
            _process=proc,
            _state=(
                HandleState.LOST_GROUP
                if isinstance(strategy, OwnedProcessGroup)
                else HandleState.LOST_CHILD
            ),
        )
    if isinstance(strategy, OwnedProcessGroup):
        if child is backend.ChildState.UNKNOWN:
            # The QUESTION failed: the library cannot say whether the leader
            # runs, and cannot say that it is gone either. The ownership is
            # unproven rather than lost, so the handle says THAT: nothing is
            # signalled on a guess, and the caller may ask again.
            state = HandleState.UNPROVEN
        elif child is backend.ChildState.ENDED:
            # The leader ENDED, and the group is what is left.
            state = HandleState.GROUP
        else:
            state = HandleState.LEADER
    else:
        state = HandleState.CHILD
    return LeftRunning(_process=proc, _state=state)


def wait_gone(proc: subprocess.Popen[Any], timeout: float) -> Reaped:
    """Wait for the child to end, and take its status.

    The status is taken with `waitpid` and not with `Popen.wait()`: when the
    child has been reaped by somebody else, CPython turns the `ECHILD` into
    the status 0, and the runner hands out no status it did not get.

    THE THREE ANSWERS ARE THREE FACTS, and they are not one answer with a
    flag on it. `ECHILD` means the child is not ours any more - somebody
    else reaped it - and the child itself is gone; but the OWNERSHIP of its
    number is lost with it, so this answer says nothing about a group that
    may still be there. The group is asked about apart, by the stop that
    reached it, and a group that could not be stopped is never called
    stopped because a leader ended - or because a leader was reaped by
    somebody else.

    A question that could not be answered is not an answer: `ECHILD` is the
    child being gone AND the ownership being lost, and the two are
    told apart by the state they leave the library in.
    """
    stop = now() + timeout
    while True:
        try:
            pid, status = os.waitpid(proc.pid, os.WNOHANG)
        except InterruptedError:
            continue
        except ChildProcessError:
            # Somebody else reaped it: it is gone, and its status is not
            # ours to know - and the ownership of its number is lost with
            # it. The child does not run any more; the group it led may
            # still be there, and it is not ours to prove.
            if proc.returncode is None:
                proc.returncode = DEAD
            return Reaped.LOST
        if pid == proc.pid:
            code = decode(status)
            if code is not None:
                proc.returncode = code
            return Reaped.OURS
        if now() >= stop:
            return Reaped.RUNNING
        time.sleep(0.001)


def wait_ended(proc: subprocess.Popen[Any], timeout: float) -> bool:
    """Wait for the child to END, WITHOUT reaping it.

    The question is asked with `waitid(WNOWAIT)`: the leader stays a zombie
    that keeps its number - and the group it leads - reserved. That is what
    the group needs: a leader that is reaped releases the number the group
    is identified by, and a group that may still hold members has to keep
    it.

    A QUESTION THAT CANNOT BE ANSWERED IS NOT AN ANSWER. Somebody else
    reaped the leader, so the library cannot ask about it any more - and the
    answer is False: the child is not running, but the group it led is not
    ours to prove, and "the group is stopped" is not a thing anybody may
    say out of a lost ownership.
    """
    stop = now() + timeout
    while True:
        try:
            if backend.exited(proc):
                return True
        except ChildProcessError:
            # Somebody else reaped it: it is gone, and the ownership of its
            # number is lost with it. It is not running any more, and the
            # group it led is not ours to prove - so the group is not
            # reported as stopped.
            return False
        except OSError:
            # The QUESTION failed: the leader may have ended and it may not,
            # and the ownership of its number is unproven rather than lost.
            # The group is not reported as stopped either - the answer is
            # not one anybody may act on.
            return False
        if now() >= stop:
            return False
        time.sleep(0.001)


def stop_and_reap(
    proc: subprocess.Popen[Any], strategy: object, deadline: float
) -> tuple[LeftRunning | None, float]:
    """Stop the child, and hand it back when the stop did not take.

    A child that refused the signal is still running, and a child nobody
    holds is a child nobody can stop. So it is handed back - with the process
    and the ownership of its group - instead of being lost behind a result
    that says the deadline stopped it.

    A GROUP that could not be stopped is handed back as well, and that is a
    different fact from a leader that is still running: the leader may be
    gone - it took the signal and ended - while the members that stayed in
    the group are not. The end of the leader is not the end of the group, so
    the group is asked about, and a group that could not be stopped comes
    back with its leader UNREAPED: the number of the leader is what the
    group is identified by, and a group that outlives the run is a group
    nobody owns.

    It returns the HANDLE - None when nothing is left running - and the
    window the cleanup still has for the LAST question about the group. A
    group that was never asked about still has the reap window: the
    cleanup may ask again, and the answer may say the handle is stale. A
    group that WAS asked about has none: the question was asked, and the
    window that asked it is gone.
    """
    reached = stop(proc, strategy, deadline)
    if isinstance(strategy, OwnedProcessGroup):
        if not reached:
            # The group may still hold members: the handle comes back, and
            # the leader stays unreaped - its number is what the group is
            # identified by, and the caller has to be able to stop it.
            #
            # The group has NOT been asked about yet, so the reap window is
            # still there: the cleanup may ask about the group once more,
            # and a group that is stopped by then does not need the caller
            # to stop it again.
            return hand_back(proc, strategy), min(BUDGETS.reap, remaining(deadline))
        if reap(proc, strategy, deadline):
            return None, 0.0
        return hand_back(proc, strategy), 0.0
    # The direct child is ASKED once and never waited for: a child that died
    # anyway is gone, and one that is still there is the caller's.
    if reap(proc, strategy, deadline):
        return None, 0.0
    return hand_back(proc, strategy), 0.0


def reap(proc: subprocess.Popen[Any], strategy: object, deadline: float) -> bool:
    """Is the stopped child GONE? - only where waiting for it is allowed.

    True when the child is gone, False when it is still running: the answer
    decides whether the child is handed back to the caller.

    The leader is NOT reaped here: it is reaped at the end of the run, after
    the group is settled, because a reaped leader's number may be handed to
    somebody else, and the group it leads may be handed to another group.

    The group strategy owns the group it stopped: the child leads the
    session this invocation created, it has this user's uid, and the signal
    was ours to deliver. So a bounded wait for it to be gone is ours too.

    THE ANSWER IS ABOUT THE LEADER, AND NOT ABOUT THE GROUP. The two are
    asked apart on purpose: a leader that is gone is not a group that is
    gone, and a group that still holds a member that runs is handed back
    even when its leader ended on the first signal. The group is asked
    about AFTER the leader is gone, because a member that is only waiting
    to be reaped is not a member that is still running.

    The direct-child strategy may NOT wait: its promise is that the deadline
    ends the WAITING and that nothing after it pushes the answer past that
    moment. A child this user cannot signal - a `sudo` that changed the
    uid - stays alive, and waiting for it would add a second the caller
    never asked for. The child is ASKED instead, without ever blocking: one
    that died anyway is gone, and one that did not is left to the caller,
    who still owns it.
    """
    if not isinstance(strategy, OwnedProcessGroup):
        # ASKED, never waited for: one question, and no sleeping. The child
        # is asked once, and the answer is the answer at that moment.
        return backend.gone(proc)
    window = min(BUDGETS.reap, remaining(deadline))
    stop = now() + window
    # The group is asked about AFTER the leader is gone, and the question
    # takes TWO looks and a hard stop between them: the room for them is
    # taken out of the window the leader is given, so the whole stage still
    # fits in the reap window.
    reserve = 3 * GROUP_TICK
    while True:
        if backend.gone(proc):
            break
        if now() >= stop - reserve:
            return False
        time.sleep(0.001)
    # The leader is gone, and the GROUP is a different question: the members
    # that stayed in it may still be running - a member that changed its
    # credentials refuses the signal - and the end of the leader says
    # nothing about them. So the group is asked about apart, and it is given
    # what is left of the window to empty itself.
    return group_stopped(proc, max(0.0, stop - now()))


def grace(policy: ProcessPolicy, finished: bool) -> float:
    """How long the readers may take to reach EOF once the child is gone.

    A run we stopped has spent its deadline, so its readers are closed at
    once: the answer comes back on time. A run that finished on its own gets
    the strategy's own drain grace, or the runner's bounded settle when the
    strategy has none.

    The window is a budget of its own, and it is the one thing that may
    answer after the deadline: the deadline bounds the CHILD, and the
    capture is what is left over.
    """
    if not finished:
        return 0.0
    if isinstance(policy.strategy, OwnedProcessGroup):
        return policy.strategy.drain_grace or 0.0
    return BUDGETS.settle


def rest_grace(policy: ProcessPolicy, finished: bool) -> float:
    """The grace the contact with the group that outlived the child gets.

    A run that FINISHED on its own has not touched the group at all: the
    child ended by itself, and the descendant that outlived it - the one
    that still holds the pipe - is exactly what the grace is for. So the
    first contact gets the whole window, and the leader's exit does not
    shorten it.

    A run that was STOPPED already gave the group its window: the child was
    asked to end, the grace was waited out, and the survivors were killed.
    The second contact is therefore the HARD STOP - a second window would
    push the answer past the budget the run promised.
    """
    if not finished or not isinstance(policy.strategy, OwnedProcessGroup):
        return 0.0
    return BUDGETS.terminate_grace


def settle(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    *,
    finished: bool,
    selector: Any,
    pipes: list[Pipe],
) -> tuple[LeftRunning | None, bool, bool]:
    """The cleanup every run ends with: stop, drain, settle the group.

    `finished` says whether the CHILD ended on its own. A run that finished
    gets the strategy's drain grace - a descendant may still hold the pipe -
    and a run that was stopped gets nothing: it spent its budget, and the
    answer comes back on time.

    The order is the contract, and it is five steps: the child or the group
    is TERMINATED, the group is given the BOUNDED TERMINATION PERIOD, the
    captured output is DRAINED, the descendants that outlived the child are
    SETTLED, and the leader is REAPED - last, while its number, and the
    group it leads, are still ours.

    The child is stopped FIRST, so the pipes are held by a process that is
    going away, and the group that outlived the child is settled AFTER the
    drain, so the last bytes of a pipe that a descendant held are still ours
    to read.

    IT HAS ONE DEADLINE. The bound of the whole cleanup is the sum of the
    windows the package documents, and every stage inside is given what is
    LEFT of it: a stage that spends more than its share pushes the answer
    past the bound, and the bound is what a caller may rely on.

    It returns what is still running (the child, or the group that outlived
    it, if the stop did not take), whether the capture finished, and whether
    a pipe failed under the reader.
    """
    drain_window = grace(policy, finished)
    deadline = now() + BUDGETS.cleanup_upper_bound(drain_window)
    left: LeftRunning | None = None
    window = 0.0
    if not finished:
        # WE stopped it. The child is stopped the way the strategy promised,
        # and a child that refused the signal is handed back instead of lost.
        left, window = stop_and_reap(proc, policy.strategy, deadline)
    # The child is gone. A DESCENDANT may still hold the pipe, so the
    # readers are given a bounded chance to reach EOF.
    complete = capture.drain(selector, pipes, min(drain_window, remaining(deadline)))
    failed = any(pipe.failed for pipe in pipes)
    # The capture did not finish: the group that outlived the child is
    # settled, and a group that could not be stopped is the CALLER's - it
    # comes back with the handle, and its leader stays unreaped.
    if not complete:
        reached = stop_the_rest(proc, policy, selector, pipes, finished, deadline)
        # A group that could not be REACHED is the caller's, and so is a
        # group that was reached and still holds a member that runs: the
        # signal went out, but the member that refused it is still there.
        #
        # A run that was STOPPED has asked that question already - the stop
        # and the reap of the leader are where it was asked - and it is not
        # asked twice: the cleanup has ONE window for it, and the bound the
        # library promises is the bound of one.
        if not reached:
            left = left or hand_back(proc, policy.strategy)
        elif finished:
            if not group_settled(proc, policy, deadline):
                left = left or hand_back(proc, policy.strategy)
        elif left is not None and stopped_now(proc, policy, min(window, remaining(deadline))):
            # The handle came back from the FIRST attempt, and the SECOND
            # attempt reached the group: the handle may be STALE. A group
            # that is stopped now - the leader has ended and nothing runs in
            # it - is not the caller's to stop, so the handle is dropped and
            # the leader is reaped HERE, and it does not stay behind as a
            # zombie for the caller to clean up.
            left = None
            reap_leader(proc)
    elif finished and isinstance(policy.strategy, OwnedProcessGroup):
        # The capture FINISHED, and the group this invocation owns may
        # still hold a member: a descendant that closed the pipes it
        # inherited and went on working belongs to this invocation, and a
        # group that outlives the run is a group nobody owns. So the owned
        # group is settled here as well - the leftover is asked to end, and a
        # group that could not be stopped comes back with the handle, and
        # its leader stays unreaped, because its number is what the group is
        # identified by.
        reached = stop_the_rest(proc, policy, selector, pipes, finished, deadline)
        # A group that could not be REACHED is the caller's, and so is a
        # group that was reached and still holds a member that runs. The
        # second question is not asked when the first one already said no.
        if not reached or not group_settled(proc, policy, deadline):
            left = left or hand_back(proc, policy.strategy)
    return left, complete, failed


def stop_the_rest(
    proc: subprocess.Popen[Any],
    policy: ProcessPolicy,
    selector: Any,
    pipes: list[Pipe],
    finished: bool,
    deadline: float,
) -> bool:
    """The capture did not finish: stop what this run still owns.

    The group strategy stops the OWNED group, so a descendant that held the
    pipe does not outlive the run that started it - the same promise the
    deadline keeps. The direct-child strategy never signals a group: the
    descendant keeps running, and only the read ends are closed here.

    The grace is what THIS contact with the group is given, and it is not
    always the strategy's grace: a group that was already asked to end and
    already waited out its grace is not asked again, and a second window
    would spend the cleanup budget twice.

    It says whether the GROUP was reached: a group that could not be
    stopped may still hold members, and the caller has to hear about that
    rather than believe the cleanup finished.
    """
    if isinstance(policy.strategy, OwnedProcessGroup):
        state = backend.group_state(proc, deadline)
        if state is backend.GroupState.EMPTY:
            # Nothing of ours is RUNNING in the group: there is nothing to
            # stop, and nothing left running either. The grace is not paid
            # for a group that is not there - a run that ends cleanly does
            # not wait for a group that has nothing in it.
            capture.drain(selector, pipes, min(BUDGETS.tail, remaining(deadline)))
            return True
        # The group is ALIVE - or it could not be looked for, and a member
        # that cannot be ruled out is a member that may still be there. The
        # stop goes out either way: it is safe while the ownership can be
        # proved, and it is the only thing that may catch the member the
        # look could not see.
        reached = kill_group(proc, min(rest_grace(policy, finished), remaining(deadline)))
        capture.drain(selector, pipes, min(BUDGETS.tail, remaining(deadline)))
        return reached
    capture.drain(selector, pipes, 0.0)
    return True


def recover(proc: subprocess.Popen[Any], strategy: object) -> LeftRunning | None:
    """What this run still owns, after a cleanup that failed.

    A leader that is GONE is not a group that is gone: the descendants of
    an owned group stay in it after the leader left it, and a group that
    outlives the run is a group nobody owns any more. So the group is asked
    to end ONE more time - hard, and while the leader is still ours - and
    the handle is handed back when the group could not be reached.

    The handle keeps the leader UNREAPED, and that is the point: an unreaped
    leader keeps its number, and the number is what the group it led is
    identified by. So the caller can still stop the group, and the group is
    not freed for somebody else while the caller holds it.

    The direct-child strategy owns no group: a child that is still running
    is the caller's, and one that is gone is nobody's.
    """
    if isinstance(strategy, OwnedProcessGroup):
        try:
            reached = kill_group(proc, 0.0)
        except Exception:
            # The stop itself failed, so the group may still hold
            # processes - and the handle is the only thing left that can
            # stop them.
            reached = False
        if not reached:
            return hand_back(proc, strategy)
        # The group was reached, so the leader is asked about once more: a
        # leader that is gone is nobody's, and one that is still there is
        # the caller's. The leader is asked about WITHOUT reaping it,
        # because a reaped leader's number is what the group is identified
        # by - and the group is asked about before that number is released.
        if wait_ended(proc, BUDGETS.reap) and group_stopped(proc, BUDGETS.reap):
            # The group is empty and the leader has ended: the leader is
            # reaped here, and its number is released. The answer of the
            # reap is not asked about - the ownership was proved a moment
            # ago, and a lost ownership in between is a race nobody can
            # win, not a fact to report.
            wait_gone(proc, BUDGETS.reap)
            return None
        return hand_back(proc, strategy)
    return hand_back(proc, strategy) if still_running(proc) else None


def reap_leader(proc: subprocess.Popen[Any]) -> None:
    """Reap the leader, if it is gone.

    A child that is still running is the CALLER's: it was handed back, and
    the caller ends it. One that is gone is reaped here, so it does not
    stay behind as a zombie - with `waitpid`, and not with `Popen.wait()`,
    which would turn a child that somebody else reaped into the status 0.

    A leader that somebody ELSE reaped is not ours to reap, and its status
    is not ours to know: it is gone, and the process is told so, so that it
    does not leave a warning about a child that is still running behind it.
    """
    state = backend.state(proc)
    if state is backend.ChildState.RUNNING:
        return
    if state is backend.ChildState.LOST:
        # Somebody else reaped it: it is gone, and its status is not ours to
        # know.
        if proc.returncode is None:
            proc.returncode = DEAD
        return
    if state is backend.ChildState.UNKNOWN:
        # The QUESTION failed: the child may be running, and a blocking wait
        # for a child that runs would hang the cleanup. So the reap is asked
        # without blocking, and a child that is still there is left to the
        # holder of the handle - the ownership of it is unproven, not lost.
        _reap_if_gone(proc)
        return
    while True:
        try:
            _, status = os.waitpid(proc.pid, 0)
            break
        except InterruptedError:
            continue
        except ChildProcessError:
            # Somebody else reaped it: it is gone, and its status is not
            # ours to know.
            if proc.returncode is None:
                proc.returncode = DEAD
            return
    code = decode(status)
    if code is not None:
        proc.returncode = code


def _reap_if_gone(proc: subprocess.Popen[Any]) -> None:
    """Reap the leader without waiting for it, and take what is there.

    The question about the leader failed, so the answer may be that it is
    still running. A wait that blocks would hang the cleanup, so the reap is
    asked without blocking: a child that has ended is taken, and one that
    runs is left to the holder of the handle.
    """
    while True:
        try:
            pid, status = os.waitpid(proc.pid, os.WNOHANG)
        except InterruptedError:
            continue
        except ChildProcessError:
            # Somebody else reaped it in the meantime: it is gone, and its
            # status is not ours to know.
            if proc.returncode is None:
                proc.returncode = DEAD
            return
        if pid == 0:
            # It is still running: it is not ours to take, and the holder of
            # the handle is the one who ends it.
            return
        code = decode(status)
        if code is not None:
            proc.returncode = code
        return


def take_status(proc: subprocess.Popen[Any]) -> int:
    """The child's own exit status, taken from the operating system.

    `Popen.wait()` and `Popen.poll()` are NOT used for this. When the child
    has been reaped by somebody else, CPython turns the `ECHILD` into the
    status 0 - so a command that failed would be reported as a command that
    succeeded. The status is taken with `waitpid` instead, and a child that
    is not ours any more is an ERROR and not a zero: the run cannot say how
    the child ended, and it says that rather than making a guess up.

    The leader is reaped HERE, after the pipes are drained and the group is
    settled - an unreaped leader keeps its number, and the group it leads,
    reserved.
    """
    while True:
        try:
            _, status = os.waitpid(proc.pid, 0)
            break
        except InterruptedError:
            # The question was interrupted, not answered: ask it again.
            continue
        except ChildProcessError as error:
            # The child is not ours any more: it is dead, and its status
            # is not ours to know. The process is told that it is dead - the
            # word CPython uses - so that it does not leave a warning about
            # a child that is still running behind it.
            if proc.returncode is None:
                proc.returncode = DEAD
            raise ChildProcessError(
                "the exit status of the child was taken by another reaper: "
                "the run cannot say how the child ended"
            ) from error
    code = decode(status)
    if code is None:
        raise RuntimeError("the child ended in a way the runner cannot report")
    # The process is told what happened, so that a later `poll` or `wait`
    # does not go looking for a status that is already ours.
    proc.returncode = code
    return code


def exit_status(
    proc: subprocess.Popen[Any],
    finished: bool,
    left: LeftRunning | None = None,
) -> int | None:
    """The child's own exit status, and the reaping of the leader.

    A run we stopped carries no exit status: the child did not choose one.
    A run that ended with the child has its own status, and the leader is
    reaped HERE - after the pipes are drained and the group is settled,
    because an unreaped leader keeps its pid, and the group it leads,
    reserved.

    A HANDLE THAT WAS HANDED BACK changes both of those: the leader is NOT
    reaped - its number is what the group it led is identified by, and the
    caller may still have to stop that group - and the status is taken
    WITHOUT reaping it, so the run can report the end the child chose and
    still keep the number reserved.

    A status that somebody else took is an ERROR and not a zero, and the
    error is the one that travels: the handle comes back with it, because
    the group the handle stands for is still the caller's.
    """
    if left is not None:
        if not finished:
            return None
        child = backend.state(proc)
        if child is backend.ChildState.RUNNING:
            # The leader has not ended, and a run cannot report a status it
            # did not get. It cannot happen - the run ended with the child -
            # and it is said rather than papered over with a zero.
            raise RuntimeError("the child has not ended, and has no exit status to report")
        if child is backend.ChildState.LOST:
            # Somebody else reaped the leader: the status is not ours to
            # know, and the run cannot say how the child ended. The handle
            # is not lost because of that - the group it stands for is
            # still the caller's, and the error carries it.
            if proc.returncode is None:
                proc.returncode = DEAD
            raise ChildProcessError(
                "the exit status of the child was taken by another reaper: "
                "the run cannot say how the child ended"
            )
        if child is backend.ChildState.UNKNOWN:
            # The QUESTION failed: the status may be there and it may not,
            # and the run cannot say how the child ended. It is a different
            # fact from a status that another reaper took - the ownership is
            # unproven, not lost - and it is said as what it is.
            raise RuntimeError(
                "the question about the child could not be answered: "
                "the run cannot say how the child ended"
            )
        try:
            code = backend.status(proc)
        except ChildProcessError as error:
            # The leader was reaped between the question above and this
            # one: the same fact, asked twice.
            if proc.returncode is None:
                proc.returncode = DEAD
            raise ChildProcessError(
                "the exit status of the child was taken by another reaper: "
                "the run cannot say how the child ended"
            ) from error
        proc.returncode = code
        return code
    if not finished:
        # The run carries no exit status, but the leader is still reaped,
        # so it does not stay behind as a zombie.
        reap_leader(proc)
        return None
    return take_status(proc)


def decode(status: int) -> int | None:
    """The exit code of a child, the way a shell reads it.

    A child that ended on its own has a code, and a child that was killed
    has the number of the signal, negated - the same answer `Popen` gives.
    None for a status the runner cannot name: a child that stopped or
    continued is not a child that ended, and there is no code to report.
    """
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return -os.WTERMSIG(status)
    return None
