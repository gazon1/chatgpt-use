"""The platform backend: how a child is started, stopped and reaped here.

Everything that is the operating system's lives in this module: the spawn
options a strategy needs, the signals that strategy is allowed to send, the
way a group is stopped, and the questions that have to be asked of a leader
without reaping it. The runner above ASKS this module questions instead of
calling the operating system itself, so a second platform is a second module
and not a second runner - the runner's job is the lifecycle, and the
lifecycle is the same everywhere.

The package supports Linux alone, so this module is the POSIX backend, and it
says so where it can be asked: `capabilities()` reports the mechanism this
host provides and the limits it has. A caller is never told more than the
operating system can keep: a POSIX process group stops the descendants that
are still IN it, and a descendant that left the group on its own is not
stopped by it - a group kill is not a containment mechanism, and this module
does not pretend otherwise.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from .supervision import DirectChildOnly, OwnedProcessGroup, TerminationStrategy

__all__ = ["Capabilities", "UnsupportedHost", "capabilities", "sigchld_ignored"]

#: How long the wait of the escalation sleeps between two looks at the clock.
_TICK = 0.01


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What the backend on this host does, and what it cannot do.

    - `mechanism` names the mechanism the strategy actually uses - the
      stable, lowercase name of it, so a consumer can log it.
    - `signals_process_group` says whether the strategy signals a PROCESS
      GROUP - the group this invocation created - or only the direct child.
      It is named after what it does and not after what it achieves: a group
      signal reaches the members that are still IN the group, and it is not
      a promise about every descendant.
    - `limits` are the promises the mechanism does NOT keep, in words. They
      are part of the report and not a footnote: a caller that needs to know
      whether a descendant that left the group survives has to be told that
      it does.
    """

    mechanism: str
    signals_process_group: bool
    limits: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.mechanism, str) or not self.mechanism:
            raise ValueError("the mechanism is a non-empty string")
        if not isinstance(self.signals_process_group, bool):
            raise ValueError("the group signal is a yes or a no")
        if not isinstance(self.limits, tuple) or not all(
            isinstance(limit, str) for limit in self.limits
        ):
            raise ValueError("the limits are a tuple of strings")


def capabilities(strategy: TerminationStrategy) -> Capabilities:
    """What this host's backend does for `strategy`, and what it cannot.

    The report is per STRATEGY, because the strategy is what picks the
    mechanism: the owned group is a process group and the direct child is a
    single process, and the two make different promises.
    """
    if isinstance(strategy, OwnedProcessGroup):
        return Capabilities(
            mechanism="posix_process_group",
            signals_process_group=True,
            limits=(
                "a descendant that leaves the group on its own is not stopped: "
                "a group kill is not a containment mechanism",
                "a successful group kill reaches at least one member of the group, "
                "not every one of them",
                "a member that changed its credentials may be beyond the caller's "
                "rights, and the signal does not take",
                "the group is asked to end with SIGTERM and the survivors are killed "
                "with SIGKILL after the grace",
                "the process that calls the library must not set SIGCHLD to SIG_IGN: "
                "the kernel would reap the leader, and the ownership of the group "
                "could not be proved",
            ),
        )
    if isinstance(strategy, DirectChildOnly):
        return Capabilities(
            mechanism="direct_child_signal",
            signals_process_group=False,
            limits=(
                "only the direct child is signalled: the descendants are not",
                "the child is not waited for after the deadline",
                "the signal is best effort: a child this user may not signal - a sudo "
                "that became root - stays alive and is handed back to the caller",
                "the process that calls the library must not set SIGCHLD to SIG_IGN: "
                "the kernel would reap the child, and its exit status could not be "
                "taken",
            ),
        )
    raise ValueError(f"{strategy!r} is not a termination strategy")


class UnsupportedHost(RuntimeError):
    """The host is in a mode this library cannot support.

    A process that set `SIGCHLD` to `SIG_IGN` - or one that inherited
    `SA_NOCLDWAIT` - has its children reaped by the KERNEL the moment they
    end, and nobody may wait for them. The library then cannot ask whether
    the leader is still its own child, cannot take the exit status of the
    child, and cannot prove that the group it created is still its own.

    Those three are the promises the package is built on, so a run in that
    mode is REFUSED instead of made on a guess. The refusal says why, and it
    comes before the child is started: nothing is left behind.
    """


def sigchld_ignored() -> bool:
    """Has this process asked the kernel to reap its children for it?

    `SIGCHLD` set to `SIG_IGN` means the kernel reaps a child as soon as it
    ends, and the child is not waitable any more: there is no zombie to
    keep its number reserved, and the group it led may be handed to another
    group. The ownership of a group cannot be proved in that mode, so the
    group is left alone - and a run is not started in it.

    `SA_NOCLDWAIT` is the same thing set from C, and Python cannot see it:
    it is a documented limit, not a checked one.
    """
    return signal.getsignal(signal.SIGCHLD) is signal.SIG_IGN


def spawn_options(strategy: TerminationStrategy) -> dict[str, Any]:
    """The spawn options `strategy` needs.

    The owned group is given a FRESH SESSION, so the group it leads is its
    own and this invocation owns it. The direct child inherits the caller's
    session and process group, exactly as a plain child does: a group it did
    not ask for is a promise it does not make, and `killpg` is never called.
    """
    return {"start_new_session": isinstance(strategy, OwnedProcessGroup)}


def stop_child(proc: subprocess.Popen[Any]) -> None:
    """Signal the direct child, and only the direct child.

    The signal is best effort: a child this user may not be able to signal
    refuses it, and the caller is handed the child rather than a promise
    that cannot be kept. No group is ever signalled here.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        proc.kill()


def stop_group(proc: subprocess.Popen[Any], grace: float) -> bool:
    """Stop the group this invocation owns, and only that group.

    The group is the child's own: it was given a fresh session for exactly
    this reason, so the group id is the child's pid - and the group id is
    the child's pid only while the child is still OURS. An unreaped leader
    keeps its number, and the group it leads with it, so the ownership is
    PROVED before the signal goes out, and a leader we cannot ask about is
    left alone: reaching for it could stop a stranger's processes.

    The stop is GRACEFUL first: the group is asked to end with SIGTERM, and
    the survivors are killed with SIGKILL once the grace is gone. The grace
    is BOUNDED, so the escalation cannot run for ever, and a grace of zero
    is the hard stop the caller asked for.

    THE GRACE IS THE GROUP'S, NOT THE LEADER'S. The wait is the WHOLE
    window, whatever the leader does: a leader that ends the moment it is
    asked leaves a descendant that is shutting itself down cleanly, and the
    descendant is what the grace is for. A leader that ends early does not
    shorten the window - the leader's exit says nothing about the members
    that are still working, and a grace that ended with the leader would be
    a grace the descendant never had.

    The ownership is PROVED AGAIN before the kill: the grace is a DELAY,
    and a leader that somebody else reaped in the meantime has a number
    that may be somebody else's now. The group is then left alone rather
    than reached for - a late kill must never land on a stranger.

    It says whether the GROUP was reached: True when the group was
    signalled - or is empty, and there is nothing left in it - and False
    when it could not be, because the ownership could not be proved or the
    signal was refused. The answer is what tells the runner whether the
    group may be left alone or whether it still has to be handed back.
    """
    if not ours(proc):
        return False
    if grace > 0:
        if not _signal_group(proc, signal.SIGTERM):
            return False
        _wait_the_grace(grace)
    if not ours(proc):
        return False
    return _signal_group(proc, signal.SIGKILL)


def ours(proc: subprocess.Popen[Any]) -> bool:
    """Is the leader still our child, and does it still hold its number?

    `waitid(WNOWAIT)` answers without reaping: a leader that is still
    waitable is a leader whose number is still ours, and the group it leads
    is ours with it. A leader we cannot ask about - one that somebody else
    reaped, or one whose question failed - is a leader whose number may be
    somebody else's by now, and the group is left alone.
    """
    while True:
        try:
            os.waitid(os.P_PID, proc.pid, _WAIT)
        except InterruptedError:
            # The question was interrupted, not answered: ask it again, in a
            # loop and not in a recursion.
            continue
        except (ChildProcessError, OSError):
            return False
        return True


def exited(proc: subprocess.Popen[Any]) -> bool:
    """Has the child ended? WITHOUT reaping it.

    `waitid(WNOWAIT)` says the child is done and leaves it waitable: it is
    a zombie that keeps its pid - and the group it leads - reserved. That
    is what the cleanup needs: the group is signalled while the leader is
    still ours, so a kill cannot land on a group the operating system
    handed to somebody else in the meantime.

    A child somebody else reaped raises: the run cannot promise an
    ownership it cannot prove, and the caller has to hear about that rather
    than get a result that says everything was tidy.
    """
    while True:
        try:
            return os.waitid(os.P_PID, proc.pid, _WAIT) is not None
        except InterruptedError:
            # The question was interrupted, not answered: ask it again.
            continue


def gone(proc: subprocess.Popen[Any]) -> bool:
    """Has the child ENDED? WITHOUT reaping it.

    The leader is reaped at the END of the run, after the group is settled:
    a reaped leader's number may be handed to another process, and the group
    it led may be handed to another group. So the question is asked without
    reaping, and the leader keeps its number until the cleanup is done.

    This is the question about the LEADER, and it is not the question about
    the GRACE: a leader that ended in the first millisecond says nothing
    about the members that are still working, and a wait that ended with the
    leader would be a wait the descendants never had. The grace belongs to
    the stop of the group - see `stop_group`.

    A leader that is not waitable any more is gone - somebody reaped it -
    and a question that failed is not an answer: a child that may be gone
    is not one that may be stopped, so it is left to the caller.
    """
    while True:
        try:
            return os.waitid(os.P_PID, proc.pid, _WAIT) is not None
        except InterruptedError:
            continue
        except ChildProcessError:
            return True
        except OSError:
            return False


#: The flags that ask the operating system about the leader WITHOUT reaping
#: it.
#:
#: `WNOWAIT` says the child is done and leaves it waitable: it is a zombie
#: that keeps its pid - and the group it leads - reserved. That is what the
#: cleanup needs: the group is signalled while the leader is still ours, so
#: a kill cannot land on a group the operating system handed to somebody else
#: in the meantime.
_WAIT = os.WEXITED | os.WNOWAIT | os.WNOHANG


def _signal_group(proc: subprocess.Popen[Any], sig: int) -> bool:
    """Signal the group the child leads, and fall back to the child itself.

    The group is gone and the child is not - a group whose members all left
    it - and then the child is signalled directly. The fallback is
    `os.kill` and not `Popen.kill()`, because the poll that `Popen.kill()`
    does first would REAP the leader - and the exit status the run has to
    report would be taken away from it by the very call that stops it.

    True when the GROUP was reached - the signal went to the group, or the
    group is empty and there is nothing of ours left in it - and False when
    it was not: the group may still hold processes, and the caller has to
    hear about it rather than believe the group is gone.
    """
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        # The group is EMPTY: there is nothing of ours left in it, so there
        # is nothing to signal - and nothing left running either. The child
        # itself is signalled anyway: it costs nothing, and the caller
        # asked for the child to end.
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(proc.pid, sig)
        return True
    except OSError:
        # The group could not be reached. The child itself is signalled as a
        # last resort, but the GROUP was not, and the members of the group
        # may still be there.
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(proc.pid, sig)
        return False
    return True


def _wait_the_grace(seconds: float) -> None:
    """Wait out the grace, and look at NOTHING else while it runs.

    The grace is the GROUP's, and the group is what the wait is for: a
    leader that ends the moment it is asked leaves a descendant that is
    shutting itself down cleanly, and the descendant is what the grace is
    for. So the whole window passes here, and the leader is not looked at
    at all - not to end the wait early, and not to be reaped.

    The wait does NOT reap either: an unreaped leader keeps its number, and
    the group it leads stays ours while the escalation is still to come.
    """
    stop = time.monotonic() + seconds
    while True:
        remaining = stop - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(remaining, _TICK))
