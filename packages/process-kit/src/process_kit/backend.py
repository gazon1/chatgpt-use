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
import enum
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from typing import Any

from .supervision import DirectChildOnly, OwnedProcessGroup, TerminationStrategy

__all__ = [
    "Capabilities",
    "ChildState",
    "GroupState",
    "UnsupportedHost",
    "capabilities",
    "group_state",
    "inventory_is_complete",
    "sigchld_ignored",
]

#: How long the wait of the escalation sleeps between two looks at the clock.
_TICK = 0.01

#: The states of a process that is dead and only waits to be reaped: a
#: zombie, and the state a process gets when it cannot be waited for any
#: more. Neither of them is running, and neither of them is a survivor.
_DEAD_STATES = ("Z", "X")

#: The capability that lets a reader look at the processes of the other
#: users - the one the kernel asks about when `hidepid` is set.
_CAP_SYS_PTRACE = 19


class ChildState(enum.Enum):
    """What the operating system says about the leader, asked WITHOUT reaping it.

    The four states are four different facts, and the difference between the
    last two is the whole ownership model of this package:

    - `RUNNING` - the leader is running. It is our child, and its number
      - and the group it leads - are ours.
    - `ENDED` - the leader has ended, and we KNOW it: the question was
      answered, and the leader is a zombie that keeps its number reserved.
    - `LOST` - somebody else REAPED the child: it is gone, and the
      ownership of its number is gone with it. The number may be handed to
      somebody else by the operating system, and the group it led may be
      handed to another group. Nothing may be signalled any more.
    - `UNKNOWN` - the QUESTION FAILED: the library cannot ask about the
      child at this moment. The child may be running and it may be gone,
      and the ownership of its number is NOT lost - it is unproven. The
      question may be asked again, and it may be answered then.

    So `ENDED` and `LOST` say the same thing about the CHILD - it does not
    run any more - and a different thing about the NUMBER: the first one
    still owns it, the second one does not. `UNKNOWN` says neither: the
    question was not answered. A caller that wants to know whether a group
    is still ours asks `ours`, and a caller that wants to know whether the
    child is still running asks `gone`.
    """

    RUNNING = "running"
    ENDED = "ended"
    LOST = "lost"
    UNKNOWN = "unknown"


class GroupState(enum.Enum):
    """What the operating system says about the GROUP, asked without a promise.

    Three answers, and the third one is the point of this enum: the members
    of a group are found by reading `/proc`, and a read that FAILS is not an
    answer.

    - `EMPTY` - the members were looked for and none of them runs. This is
      the only answer that may be reported as "the group is stopped".
    - `ALIVE` - a member that RUNS was found. The group is still there.
    - `UNKNOWN` - the members could not be looked for, or one of them could
      not be read, and a member cannot be ruled out. The group is NOT
      reported as empty: an unreadable entry is not proof of an absent one.

    `ALIVE` wins over `UNKNOWN`: a member that was found is a fact, and a
    fact beats the doubt about the entries that could not be read.
    """

    EMPTY = "empty"
    ALIVE = "alive"
    UNKNOWN = "unknown"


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
    single process, and the two make different promises. And it is per
    READER: a limit that belongs to the host and not to this process is
    not named here - a reader that may trace every process sees what a
    reader that may not cannot see.
    """
    if isinstance(strategy, OwnedProcessGroup):
        return Capabilities(
            mechanism="posix_process_group",
            signals_process_group=True,
            limits=_group_limits(inventory_is_complete()),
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
                "a process that set SIGCHLD to SIG_IGN is REFUSED before the child "
                "is started: the kernel would reap the child, and its exit status "
                "could not be taken",
                "the process that calls the library must not set SA_NOCLDWAIT, and "
                "must not reap the library's children itself: it is a precondition "
                "that cannot be checked - the library cannot see the flag, and it "
                "does not pretend to have refused a host it cannot recognise - and "
                "the exit status of the child could not be taken",
            ),
        )
    raise ValueError(f"{strategy!r} is not a termination strategy")


def _group_limits(whole_listing: bool) -> tuple[str, ...]:
    """The limits of the owned group, as they are on THIS host.

    The report is per STRATEGY and per READER: the limits are not a
    property of the mechanism alone but of the host it runs on and of the
    process that asks. The one that depends on the reader is the limit of
    the LISTING: a member that cannot be seen cannot be ruled out, and a
    member of another user is not seen by a reader that may not trace it -
    but a reader that MAY trace sees every process whatever the mount says.

    So the limit of the listing is named only when the listing is not the
    whole truth for this process: a report that named it for a reader that
    sees everything would be a limit that is not there, and a caller that
    trusts the report would refuse a strategy the host supports.
    """
    listing_limit = (
        "the members of the group are looked for in /proc, and a member "
        "this process may not see - another user, on a host with hidepid - "
        "cannot be ruled out: an entry that cannot be read is a member that "
        "cannot be ruled out, and on a host whose /proc mount hides the "
        "processes of the other users the member is not even IN the "
        "listing, so the group is NOT reported as empty and the handle "
        "comes back to the caller on every run of the group strategy",
    )
    return (
        *(() if whole_listing else listing_limit),
        "a descendant that leaves the group on its own is not stopped: "
        "a group kill is not a containment mechanism",
        "a group kill reaches at least one member the caller may signal, "
        "and not every one of them: a member that changed its credentials "
        "is not reached, and the group is asked about again - a group that "
        "still holds a member that runs is handed back to the caller, with "
        "its leader unreaped",
        "the members of the group are looked for in /proc, and the look is "
        "a snapshot: a member that forks while the snapshot is taken "
        "leaves a child the snapshot cannot see, so the group is asked "
        "about twice, and only two looks in a row that find nothing "
        "running make the group empty; a look that could not be read "
        "breaks the pair, because an unreadable entry is not an absent "
        "one; a hard stop goes out between the two looks and is what "
        "catches that child, and a member that forks after that stop can "
        "still leave a child the last look cannot see: a process group "
        "is not a containment mechanism",
        "the group is asked to end with SIGTERM and the survivors are killed "
        "with SIGKILL after the grace",
        "a process that set SIGCHLD to SIG_IGN is REFUSED before the child "
        "is started: the kernel would reap the leader, and the ownership "
        "of the group could not be proved",
        "the process that calls the library must not set SA_NOCLDWAIT, and "
        "must not reap the library's children itself: it is a precondition "
        "that cannot be checked - the library cannot see the flag, and it "
        "does not pretend to have refused a host it cannot recognise - and "
        "the ownership of the group rests on the leader being waitable as "
        "our own child",
        "the ownership of the group is proved and the signal is sent in the "
        "same breath - two system calls apart and nothing in between - and the "
        "proof does not reserve the leader against a reaper of the "
        "caller's own: a reaper that took the leader in that breath could "
        "make the number somebody else's, which is the reason the caller "
        "must not reap the library's children",
    )


class UnsupportedHost(RuntimeError):
    """The host is in a mode this library cannot support.

    A process that set `SIGCHLD` to `SIG_IGN` has its children reaped by the
    KERNEL the moment they end, and nobody may wait for them. The library
    then cannot ask whether the leader is still its own child, cannot take
    the exit status of the child, and cannot prove that the group it created
    is still its own.

    Those three are the promises the package is built on, so a run in that
    mode is REFUSED instead of made on a guess. The refusal says why, and it
    comes before the child is started: nothing is left behind.

    `SA_NOCLDWAIT` is the same thing set from C, and Python cannot see it:
    it is a documented PRECONDITION of the calling process and not a
    checked one, and the library does not pretend to have refused a host it
    cannot recognise.
    """


def sigchld_ignored() -> bool:
    """Has this process asked the kernel to reap its children for it?

    `SIGCHLD` set to `SIG_IGN` means the kernel reaps a child as soon as it
    ends, and the child is not waitable any more: there is no zombie to
    keep its number reserved, and the group it led may be handed to another
    group. The ownership of a group cannot be proved in that mode, so the
    group is left alone - and a run is not started in it.

    `SA_NOCLDWAIT` is the same thing set from C, and Python cannot see it:
    it is a documented limit, not a checked one. So is a reaper of the
    caller's own that takes the status of the library's children - the
    library cannot ask about a child it no longer owns.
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


def stop_child(proc: subprocess.Popen[Any]) -> bool:
    """Signal the direct child, and only the direct child.

    The signal is best effort: a child this user may not be able to signal
    refuses it, and the caller is handed the child rather than a promise
    that cannot be kept. No group is ever signalled here.

    The signal goes through `os.kill` and not through `Popen.kill()`, for
    the reason the group kill does: the poll that `Popen.kill()` does first
    would REAP the leader, and a reaped number may be handed to somebody
    else. The state of the child is asked about first, so a child that
    somebody else reaped is not signalled at all - its number may be
    somebody else's now - and a child that has ALREADY ended is not
    signalled again: there is nothing left to stop, and the end of the
    child is the answer already.

    It says whether the child was REACHED: True when the signal went to it
    (or it was already gone) and False when the signal was refused. A child
    that refused the signal is still running, and the caller has to hear
    about it rather than believe the child was stopped.
    """
    child = state(proc)
    if child is ChildState.LOST:
        # Somebody else reaped it: it does not run any more, and its number
        # may be somebody else's now, so it is not signalled.
        return True
    if child is ChildState.UNKNOWN:
        # The QUESTION FAILED: the child may be running and it may be gone,
        # and the ownership of its number is unproven rather than lost. No
        # signal goes out on a guess - and the answer says that the child
        # was NOT reached, because it was not.
        return False
    if child is ChildState.ENDED:
        # It has already ended: there is nothing to stop, and a signal to a
        # child that is gone would say nothing that its state does not.
        return True
    try:
        os.kill(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        # It is gone already.
        return True
    except OSError:
        # The signal was refused: the child is still running, and the
        # caller has to know that.
        return False
    return True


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
    than reached for - a late kill must never land on a stranger. The proof
    is taken where the signal is sent - in the same breath, two system
    calls apart and nothing in between - and not here, so that there is
    nothing between the proof and the signal that could take the leader
    away.

    It says whether the GROUP was STOPPED: True when every member the
    caller may signal took the final signal - or the group was empty, and
    there was nothing left in it - and False when it could not be, because
    the ownership could not be proved or the signal was refused for at
    least one member. A member that changed its credentials is refused,
    and it is still there.

    THE ANSWER IS ABOUT THE GROUP, AND NOT ABOUT THE LEADER. A leader that
    ended the moment it was asked says nothing about the members that are
    still working, and a leader that is gone is not a group that is gone.
    So the answer is what tells the runner whether the group may be left
    alone or whether it still has to be handed back - and a leader that
    ended is never the proof that the group ended.
    """
    if grace > 0:
        if not _signal_group(proc, signal.SIGTERM):
            return False
        _wait_the_grace(grace)
    return _signal_group(proc, signal.SIGKILL)


def ours(proc: subprocess.Popen[Any]) -> bool:
    """Is the leader still our child, and does it still hold its number?

    `waitid(WNOWAIT)` answers without reaping: a leader that is still
    waitable is a leader whose number is still ours, and the group it leads
    is ours with it. A leader we cannot ask about - one that somebody else
    reaped, or one whose question failed - is a leader whose number may be
    somebody else's by now, and the group is left alone.
    """
    try:
        _ask(proc, os.WEXITED)
    except (ChildProcessError, OSError):
        # Nobody answered: the child was reaped by somebody else, or the
        # question failed. Neither of them proves that the number is ours.
        return False
    return True


def group_state(proc: subprocess.Popen[Any], deadline: float | None = None) -> GroupState:
    """What does the group this invocation owns still hold?

    The group kill says that the signal was DELIVERED - to at least one
    member the caller may signal - and not that every member took it. A
    member that changed its credentials refuses the signal of the user that
    started it, and the operating system says nothing about it: the kill
    succeeds, the member lives on, and a group that was "stopped" is not
    stopped at all. The end of the LEADER says nothing either - the members
    that stayed in the group are still there, working or not.

    So the question is not whether the signal went out; it is whether the
    group still holds a member that is RUNNING. The kernel keeps the
    members of a group in `/proc`: the state and the group of every process
    are in its `stat` line, and a member of the group is a process whose
    group is that number.

    A member that is a ZOMBIE is dead - it only waits to be reaped - and a
    zombie is not a survivor. The LEADER is not one either: it is the
    caller's own child, the runner asks about it apart, and a leader that
    is still running is not a member that outlived the group.

    A READ THAT FAILED IS NOT AN ABSENCE. The members are found by reading
    `/proc`, and a read can fail: a host with `hidepid`, a member that
    belongs to another user, a directory this process may not open. An
    entry that could not be read is a member that could not be RULED OUT,
    and a member that could not be ruled out is not a proof that the group
    is empty. So the answer is one of three: `EMPTY` when every entry was
    read and none of them is a running member, `ALIVE` when a running
    member was found, and `UNKNOWN` when an entry could not be read or could
    not be parsed - the group is then NOT confirmed empty, and the caller
    keeps the handle rather than take a group that nobody could look at for
    a group that was stopped.

    A PROCESS THAT WENT AWAY IS NOT A SURVIVOR: the entry that is gone by
    the time it is read is a process that ended, and an ended process is not
    a member that runs. That is the one read failure that IS an answer, and
    it is the one the kernel makes for us: the file is simply not there.

    THE ANSWER IS A SNAPSHOT, and a snapshot can miss a member: a member
    that forks WHILE the snapshot is taken leaves a child the snapshot
    cannot see - a new pid lands in the middle of the range, and the walk
    has already passed it. So the caller asks the group TWICE, and only two
    looks in a row that find nothing running make the group empty.

    AND A LISTING THAT IS NOT THE WHOLE TRUTH IS NOT A LOOK THAT FOUND
    NOTHING. On a host whose `/proc` mount hides the processes of the other
    users, a member that changed its credentials is not an entry that could
    not be read - it is an entry that is NOT THERE, and the walk finds
    nothing because the member was never in the listing. The host says so
    in the options of the mount, and the answer is then `UNKNOWN`: the
    group cannot be confirmed empty, and the caller keeps the handle rather
    than take a group that could not be looked at for a group that was
    stopped.
    THE LOOK IS BOUNDED, because the cleanup is. The members are found by
    walking the listing of `/proc`, and the walk of a host with a great many
    processes - or with a great many processes coming and going - is work,
    and work that is not bounded is work that can outlast the window it
    belongs to. So the walk is given the deadline of the phase it serves,
    and a look that runs out of time is NOT a look that found nothing: it
    is `UNKNOWN`, and the group is not confirmed empty because of it. The
    clock is read for every entry - the read of an entry costs far more
    than the read of the clock - and it is read once more when the walk is
    over, so a walk that ended LATE is not a walk that found nothing
    running either. The library would rather hand a handle back than
    promise a bound it does not keep.
    """
    pgid = proc.pid
    unknown = False
    try:
        # The listing is walked, and not collected: the walk of a host with
        # a great many processes is work, and work that is not bounded is
        # work that can outlast the cleanup it belongs to.
        with os.scandir("/proc") as entries:
            for entry in entries:
                if deadline is not None and time.monotonic() >= deadline:
                    # The look was NOT FINISHED: a look that ran out of
                    # time found nothing that proves the group is empty,
                    # and the group is not confirmed empty because of
                    # it.
                    return GroupState.UNKNOWN
                name = entry.name
                if not name.isdigit() or int(name) == pgid:
                    # The leader is the runner's own child, and it is asked
                    # about apart: it is not a member that outlived the
                    # group.
                    continue
                try:
                    line = _read_stat(name)
                except FileNotFoundError:
                    # The process went away while the group was read: it is
                    # not a member that is still running.
                    continue
                except OSError:
                    # The entry could not be READ: the member cannot be
                    # ruled out, so the group is not confirmed empty.
                    unknown = True
                    continue
                member = _member(line)
                if member is None:
                    # The line does not parse: the group of that process
                    # cannot be told, so it cannot be ruled out either.
                    unknown = True
                    continue
                state, group = member
                if group != pgid or state in _DEAD_STATES:
                    continue
                return GroupState.ALIVE
    except OSError:
        # The members cannot be looked for, so the group cannot be
        # confirmed empty: nobody is told a group that was not looked at was
        # stopped.
        return GroupState.UNKNOWN
    if deadline is not None and time.monotonic() >= deadline:
        # The walk is over, but it is over LATE: the look did not finish
        # inside the window it was given, and a look that ran out of time is
        # not a look that found nothing running. The group is not confirmed
        # empty because of it.
        return GroupState.UNKNOWN
    if unknown:
        return GroupState.UNKNOWN
    if not inventory_is_complete():
        # The listing of /proc is INCOMPLETE on this host: the processes of
        # other users are not in it at all, so a member that changed its
        # credentials is not an entry that could not be read - it is an
        # entry that is NOT THERE. The group cannot be confirmed empty, and
        # a group that cannot be confirmed empty is not a stopped group.
        return GroupState.UNKNOWN
    return GroupState.EMPTY


def _read_stat(name: str) -> bytes:
    """The `stat` line of a process, read out of `/proc`.

    The read is a separate step so that the ways it can FAIL are visible:
    a file that is not there is a process that went away, and any other
    failure is a member that cannot be ruled out. The two are told apart by
    the kind of failure, and only the first one is an answer.
    """
    with open(f"/proc/{name}/stat", "rb") as handle:
        return handle.read()


def inventory_is_complete() -> bool:
    """Is the listing of `/proc` the whole truth about the processes?

    The members of a group are found by READING `/proc`, and the reading is
    only as good as the listing it walks. A host with `hidepid` does not
    list the processes of the other users at all - they are not entries
    that could not be read, they are entries that are NOT THERE - and a
    member of our group that changed its credentials is one of them.

    So the inventory has to be asked about: on such a host the group cannot
    be confirmed empty, and the answer is `UNKNOWN` rather than `EMPTY`.
    The host says so in the options of the `/proc` mount itself, which is
    where the kernel publishes the setting it was mounted with.

    A reader that may TRACE may look at every process whatever `hidepid`
    says, so the question is not asked for such a reader. The reader is
    asked about rather than guessed at: a root inside a user namespace is
    not a reader that may look at all of them, and the privilege of the
    uid says nothing about the capabilities the process holds. And a
    capability of a namespace of the caller's own reaches the processes of
    that namespace and not the ones of the host, so the capability counts
    only in the initial user namespace.

    AND A MOUNT TABLE THAT CANNOT BE READ IS NOT A PROOF OF ANYTHING.
    The library cannot say that the listing is whole when it cannot say
    whether the host hides the other users' processes, and the answer it
    may not give is the answer that says the group is empty. So the
    inventory is reported as incomplete, and the group is `UNKNOWN`.
    """
    if _may_trace():
        return True
    lines = _mount_info_lines()
    if lines is None:
        return False
    return not _hides_other_users(lines)


def _mount_info_lines() -> list[str] | None:
    """The mount table of this process, or `None` when it cannot be read.

    The table is where the kernel publishes the options the `/proc` mount
    was mounted with, and the options are what the answer about the
    listing is made of. A table that cannot be read is `None` and not an
    empty list: a table that says nothing is not a table that says
    "nothing is hidden".
    """
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as handle:
            return handle.read().splitlines()
    except OSError:
        return None


def _may_trace() -> bool:
    """May this process look at the processes of the other users?

    The kernel hides them from a reader that may not trace them, and the
    privilege of the uid is not the thing that counts: a root inside a
    user namespace may not trace anything outside it. So the CAPABILITIES
    of this process are read, and `CAP_SYS_PTRACE` is the one that lets a
    reader see the processes of the other users whatever `hidepid` says -
    but only in the INITIAL user namespace, where a capability reaches the
    processes of the other users at all.

    A capability set that cannot be read is not a capability: the answer
    is that the reader may not trace, and the listing is asked about.
    """
    effective = _effective_capabilities()
    if effective is None:
        return False
    if not effective & (1 << _CAP_SYS_PTRACE):
        return False
    return _in_the_initial_user_namespace()


def _in_the_initial_user_namespace() -> bool:
    """Is this process in the user namespace the kernel started with?

    A capability of a process in a user of its own reaches the processes
    of that namespace and not the ones outside it, so `CAP_SYS_PTRACE` in
    a namespace of the caller's own says nothing about the processes of
    the other users of the host. The mapping of the ids says which
    namespace this is: the initial one maps every id to itself.
    """
    lines = _uid_map_lines()
    if lines is None:
        return False
    for line in lines:
        fields = line.split()
        if len(fields) == 3 and fields[0] == "0" and fields[1] == "0":
            return fields[2] == "4294967295"
    return False


def _uid_map_lines() -> list[str] | None:
    """The mapping of the ids of this process, or `None`."""
    try:
        with open("/proc/self/uid_map", encoding="utf-8", errors="replace") as handle:
            return handle.read().splitlines()
    except OSError:
        return None


def _effective_capabilities() -> int | None:
    """The effective capabilities of this process, or `None`.

    The kernel publishes them in `/proc/self/status`, and `None` means the
    question could not be answered: a reader that cannot say what it may
    do may not do anything it cannot prove.
    """
    try:
        with open("/proc/self/status", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if not line.startswith("CapEff:"):
                    continue
                try:
                    return int(line.split(":", 1)[1].strip(), 16)
                except ValueError:
                    return None
    except OSError:
        return None
    return None


def _hides_other_users(lines: list[str]) -> bool:
    """Does the `/proc` mount hide the processes of the other users?

    The mount table says where `/proc` is mounted and with which options,
    and the `hidepid` option is one of them. The parsing is its own step,
    so the ways the mount table can look are visible and can be tried.
    """
    for line in lines:
        head, _, tail = line.partition(" - ")
        if not tail:
            continue
        fields = head.split()
        if len(fields) < 6 or fields[4] != "/proc":
            continue
        super_fields = tail.split()
        if not super_fields or super_fields[0] != "proc":
            continue
        options = fields[5].split(",")
        if len(super_fields) > 2:
            options += super_fields[2].split(",")
        for option in options:
            if not option.startswith("hidepid="):
                continue
            if option.split("=", 1)[1] != "0":
                return True
    return False


def _member(line: bytes) -> tuple[str, int] | None:
    """The state and the group of a process, from its `stat` line.

    The line is `pid (name) state parent group ...`, and the name may hold
    any character - a bracket among them - so the fields are read from
    AFTER the last bracket, which is the one that closes the name. The
    fields are the state, the parent and the group, in that order.
    """
    end = line.rfind(b")")
    if end < 0:
        return None
    fields = line[end + 1 :].split()
    if len(fields) < 3:
        return None
    try:
        group = int(fields[2])
    except ValueError:
        return None
    return fields[0].decode("ascii", "replace"), group


def state(proc: subprocess.Popen[Any]) -> ChildState:
    """What the operating system says about the leader, asked WITHOUT reaping it.

    The question is `waitid(WNOWAIT)`: it answers without reaping, so a
    leader that has ended stays a zombie that keeps its number - and the
    group it leads - reserved. The answer is one of the four states, and
    the two that are not plain liveness answers are the ones the ownership
    model turns on: `LOST` is somebody else having reaped the child, so
    the library cannot ask about it any more and cannot prove that its
    number is still its own, and `UNKNOWN` is the question itself having
    failed, so the number is unproven rather than lost and the question
    may be asked again.
    """
    try:
        info = _ask(proc, os.WEXITED)
    except ChildProcessError:
        # Somebody else reaped the child: the number is not ours any more,
        # and it may be somebody else's by now.
        return ChildState.LOST
    except OSError:
        # The question failed: nobody reaped the child, and the ownership
        # is unproven rather than lost. The question may be asked again.
        return ChildState.UNKNOWN
    return ChildState.ENDED if info is not None else ChildState.RUNNING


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
    return _ask(proc, os.WEXITED) is not None


def gone(proc: subprocess.Popen[Any]) -> bool:
    """Has the child ENDED, and do we KNOW that it has? WITHOUT reaping it.

    The leader is reaped at the END of the run, after the group is settled:
    a reaped leader's number may be handed to another process, and the group
    it led may be handed to another group. So the question is asked without
    reaping, and the leader keeps its number until the cleanup is done.

    This is the question about the LEADER, and it is not the question about
    the GRACE: a leader that ended in the first millisecond says nothing
    about the members that are still working, and a wait that ended with the
    leader would be a wait the descendants never had. The grace belongs to
    the stop of the group - see `stop_group`.

    A leader that is not waitable any more is UNKNOWN, not gone: somebody
    else reaped it, and the library cannot ask about it - and cannot prove
    that the group it led is still its own. A question that failed is not an
    answer either. So the answer is True only when the leader has ended
    and we saw it end; the state that is not that is `state`, and a caller
    that has to know whether the group is still ours asks `ours`.
    """
    return state(proc) is ChildState.ENDED


def status(proc: subprocess.Popen[Any]) -> int:
    """The child's own exit status, taken WITHOUT reaping it.

    `waitid(WNOWAIT)` reads the status and leaves the child waitable: it is
    a zombie that keeps its number - and the group it leads - reserved. A
    run that has to keep that number - a group that outlived the child and
    could not be stopped - reports the status the child chose and still
    owns the group the caller has to stop.

    The status is the child's own, in the shell's own words: the exit code
    of a child that exited, and the negated number of the signal that
    killed it. A child that stopped or continued has no code to report, and
    the runner says so rather than making one up.

    A child that somebody else reaped has no status to give: the question
    raises `ChildProcessError`, and the caller hears about a status that is
    not ours instead of getting one that was made up.
    """
    info = _ask(proc, os.WEXITED)
    if info is None:
        raise RuntimeError("the child has not ended, and has no status to give")
    if info.si_code == os.CLD_EXITED:
        return info.si_status
    if info.si_code in (os.CLD_KILLED, os.CLD_DUMPED):
        return -info.si_status
    raise RuntimeError("the child ended in a way the runner cannot report")


def _ask(proc: subprocess.Popen[Any], options: int) -> os.waitid_result | None:
    """Ask the operating system about the leader, WITHOUT reaping it.

    The question is `waitid`, and the flags say what it is about: `WNOWAIT`
    leaves the child waitable, so a leader that has ended stays a zombie
    that keeps its number - and the group it leads - reserved, and `WNOHANG`
    makes the question answer `None` instead of waiting when the child is
    still running.

    `None` means "it is still running", and a `ChildProcessError` means the
    question cannot be answered at all: the child was reaped by somebody
    else, so the library cannot ask about it any more - and cannot prove
    that its number is still its own.
    """
    while True:
        try:
            return os.waitid(os.P_PID, proc.pid, options | os.WNOWAIT | os.WNOHANG)
        except InterruptedError:
            # The question was interrupted, not answered: ask it again, in a
            # loop and not in a recursion.
            continue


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

    THE PROOF AND THE SIGNAL ARE AS CLOSE AS THE OPERATING SYSTEM ALLOWS.
    The ownership of the group is proved HERE, in the same breath as the
    signal: the proof is `waitid(WNOWAIT)`, and the signal follows it with
    nothing in between - no work, no wait, no other question. The proof
    says that the leader is still our child and still holds its number,
    and a number that is still held cannot be handed to somebody else.

    AND THE PROOF DOES NOT RESERVE THE CHILD AGAINST ANOTHER WAITER.
    `waitid(WNOWAIT)` leaves the child where it is - and a reaper of the
    CALLER's own that takes the status in the breath between the proof and
    the signal could make the number somebody else's by now. That is the
    reason the calling process must not reap the library's children: the
    precondition is not a formality, it is the condition the proof rests
    on, and the proof is the reason a group kill does not land on a
    stranger's processes. There is no narrower window to be had - a group
    has no handle of its own that the kernel could refuse to reuse - so
    the window is as small as it can be and the precondition is stated.

    The group is gone and the child is not - a group whose members all left
    it - and then the child is signalled directly. The fallback is
    `os.kill` and not `Popen.kill()`, because the poll that `Popen.kill()`
    does first would REAP the leader - and the exit status the run has to
    report would be taken away from it by the very call that stops it.

    True when the GROUP was reached - the signal went to the group, or the
    group is empty and there is nothing of ours left in it - and False when
    it was not: the ownership could not be proved, or the signal was
    refused - the group may still hold processes, and the caller has to
    hear about it rather than believe the group is gone.
    """
    if not ours(proc):
        # The ownership could not be proved: the number may be somebody
        # else's by now, so the group is left alone rather than reached for.
        return False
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
