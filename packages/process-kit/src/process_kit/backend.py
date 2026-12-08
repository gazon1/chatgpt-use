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
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .supervision import DirectChildOnly, OwnedProcessGroup, TerminationStrategy

__all__ = ["Capabilities", "capabilities"]

#: How long the wait of the escalation sleeps between two looks at the clock.
_TICK = 0.01


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What the backend on this host does, and what it cannot do.

    - `mechanism` names the mechanism the strategy actually uses - the
      stable, lowercase name of it, so a consumer can log it.
    - `stops_descendants` says whether the strategy stops the descendants of
      the child, or only the child itself.
    - `limits` are the promises the mechanism does NOT keep, in words. They
      are part of the report and not a footnote: a caller that needs to know
      whether a descendant that left the group survives has to be told that
      it does.
    """

    mechanism: str
    stops_descendants: bool
    limits: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.mechanism, str) or not self.mechanism:
            raise ValueError("the mechanism is a non-empty string")
        if not isinstance(self.stops_descendants, bool):
            raise ValueError("the descendant promise is a yes or a no")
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
            stops_descendants=True,
            limits=(
                "a descendant that leaves the group on its own is not stopped: "
                "a group kill is not a containment mechanism",
                "a successful group kill reaches at least one member of the group, "
                "not every one of them",
                "a member that changed its credentials may be beyond the caller's "
                "rights, and the signal does not take",
                "the group is asked to end with SIGTERM and the survivors are killed "
                "with SIGKILL after the grace",
            ),
        )
    if isinstance(strategy, DirectChildOnly):
        return Capabilities(
            mechanism="direct_child_signal",
            stops_descendants=False,
            limits=(
                "only the direct child is signalled: the descendants are not",
                "the child is not waited for after the deadline",
                "the signal is best effort: a child this user may not signal - a sudo "
                "that became root - stays alive and is handed back to the caller",
            ),
        )
    raise ValueError(f"{strategy!r} is not a termination strategy")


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


def stop_group(proc: subprocess.Popen[Any], grace: float) -> None:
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
    """
    if not ours(proc):
        return
    if grace > 0:
        _signal_group(proc, signal.SIGTERM)
        _wait_the_grace(grace)
    if not ours(proc):
        return
    _signal_group(proc, signal.SIGKILL)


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


def _signal_group(proc: subprocess.Popen[Any], sig: int) -> None:
    """Signal the group the child leads, and fall back to the child itself.

    The group is gone and the child is not - a group whose members all left
    it - and then the child is signalled directly. The fallback is
    `os.kill` and not `Popen.kill()`, because the poll that `Popen.kill()`
    does first would REAP the leader - and the exit status the run has to
    report would be taken away from it by the very call that stops it.
    """
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(proc.pid, sig)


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


#: The name every boundary this library creates starts with.
#:
#: A boundary is a directory under the cgroup this process belongs to, and
#: its name says who made it: a directory nobody can account for is a
#: directory nobody can clean up.
_LABEL = "process-kit"

#: How much of a boundary's name is random.
#:
#: Two invocations in the same process must not share a boundary, and a
#: boundary of a process that is gone must not be picked up by the next
#: one.
_RANDOM = 8


class OwnershipUnavailable(RuntimeError):
    """The ownership boundary cannot be created on this host.

    The tree strategy REFUSES the spawn when this is raised. There is no
    fallback to a process group: a fallback that keeps the promise's words
    and drops its meaning is worse than a refusal, because the caller
    cannot see it.
    """


@dataclass(frozen=True, slots=True)
class CgroupSupport:
    """What this host offers for the ownership boundary.

    - `available` says whether a boundary can be created at all.
    - `reason` says why it cannot, in words a caller can act on.
    - `kill_supported` says whether the kernel has `cgroup.kill` - the
      interface that kills a whole cgroup in one write. It needs Linux
      5.14 or newer; without it the boundary is still usable, and the
      survivors are killed one process at a time.
    - `root` is the directory the boundaries are created under, when there
      is one.
    """

    available: bool
    reason: str
    kill_supported: bool
    root: Path | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.available, bool):
            raise ValueError("the availability is a yes or a no")
        if not isinstance(self.reason, str):
            raise ValueError("the reason is a string")
        if not isinstance(self.kill_supported, bool):
            raise ValueError("the kill support is a yes or a no")


@dataclass(frozen=True, slots=True)
class Boundary:
    """One invocation's ownership boundary: a cgroup v2 directory.

    A cgroup is a property of the PROCESS and not of the group it belongs
    to: every descendant inherits it, and neither `setsid()` nor
    `setpgid()` moves a process out of it. That is the whole reason this
    boundary exists - a process group is a group, and a descendant can
    leave a group.
    """

    path: Path

    @property
    def procs(self) -> Path:
        """The file that lists the processes inside the boundary."""
        return self.path / "cgroup.procs"

    @property
    def kill(self) -> Path:
        """The file that kills everything inside the boundary, when the
        kernel has it."""
        return self.path / "cgroup.kill"

    def members(self) -> tuple[int, ...]:
        """The pids inside the boundary, as the kernel lists them.

        An empty tuple means the boundary holds nothing: either it never
        held anything, or everything in it is gone.
        """
        try:
            raw = self.procs.read_text()
        except OSError:
            # A boundary that was removed under us, or a file we may not
            # read: the answer is "nothing we can see", and the caller
            # treats it as the end of the tree rather than as a failure.
            return ()
        pids: list[int] = []
        for line in raw.split():
            try:
                pids.append(int(line))
            except ValueError:
                continue
        return tuple(pids)

    def signal(self, sig: int) -> None:
        """Ask every member of the boundary to end.

        The signal is best effort, and a member that may not be signalled
        - one that changed its credentials - is left alone: the boundary
        is stopped as far as this user's rights reach.
        """
        for pid in self.members():
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError, OSError):
                continue

    def kill_all(self) -> None:
        """Kill every member of the boundary, and everything that joins it.

        The kernel's own `cgroup.kill` is used when it is there: it kills
        the whole cgroup in ONE write, and it does not miss a process that
        is on its way in. Without it the members are killed one at a time,
        which is the older interface and a slightly weaker promise.
        """
        if self.kill.exists():
            try:
                fd = os.open(self.kill, os.O_WRONLY)
                try:
                    os.write(fd, b"1")
                finally:
                    os.close(fd)
                return
            except OSError:
                pass
        for pid in self.members():
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                continue

    def is_empty(self) -> bool:
        """Is the boundary empty?"""
        return not self.members()

    def remove(self) -> None:
        """Remove the boundary - and only an EMPTY one may be removed.

        The kernel refuses to remove a cgroup that still holds a process,
        and that refusal is the point: a boundary is not taken away from
        the processes inside it.
        """
        self.path.rmdir()


def cgroup_support() -> CgroupSupport:
    """What this host offers for the ownership boundary.

    The question is asked by TRYING: a mount point that is there, a
    directory that may be written and a cgroup that may be created are
    three different things, and the only honest answer is the one the
    kernel gives. The probe creates a cgroup and removes it again, and
    leaves nothing behind.
    """
    mount = _unified_mount()
    if mount is None:
        return CgroupSupport(
            available=False,
            reason="the host has no unified cgroup v2 hierarchy",
            kill_supported=False,
        )
    own = _own_cgroup(mount)
    if own is None:
        return CgroupSupport(
            available=False,
            reason="this process belongs to no cgroup of the unified hierarchy",
            kill_supported=False,
            root=mount,
        )
    if not os.access(own, os.W_OK | os.X_OK):
        return CgroupSupport(
            available=False,
            reason=f"{own} is not writable by this user",
            kill_supported=False,
            root=mount,
        )
    probe = own / f"{_LABEL}-probe-{os.getpid()}"
    try:
        probe.mkdir()
    except OSError as error:
        return CgroupSupport(
            available=False,
            reason=f"a cgroup cannot be created under {own}: {error.strerror}",
            kill_supported=False,
            root=mount,
        )
    # A probe that could not be removed is litter, and it is not a reason
    # to refuse every spawn.
    with contextlib.suppress(OSError):
        probe.rmdir()
    return CgroupSupport(
        available=True,
        reason="",
        kill_supported=(own / "cgroup.kill").exists(),
        root=mount,
    )


def create_boundary() -> Boundary:
    """Create the ownership boundary of ONE invocation.

    The boundary is a cgroup v2 directory under the cgroup this process
    belongs to, and its name says who made it. The caller owns it from
    here on: it is removed when the invocation ends, and it is never
    removed while a process is still inside it.
    """
    support = cgroup_support()
    if not support.available or support.root is None:
        raise OwnershipUnavailable(support.reason)
    own = _own_cgroup(support.root)
    if own is None:
        raise OwnershipUnavailable("this process belongs to no cgroup of the unified hierarchy")
    name = f"{_LABEL}-{os.getpid()}-{uuid.uuid4().hex[:_RANDOM]}"
    path = own / name
    try:
        path.mkdir()
    except OSError as error:
        raise OwnershipUnavailable(
            f"the ownership boundary could not be created at {path}: {error.strerror}"
        ) from error
    return Boundary(path)


def placement(boundary: Boundary) -> Callable[[], None]:
    """The function that puts the child into the boundary BEFORE it runs.

    The child moves ITSELF: it writes to the boundary's `cgroup.procs`
    before it executes the command, and the write moves the writer. So
    there is no window in which the user's command runs outside the
    boundary - not even a short one - and every descendant the command
    creates inherits the boundary.

    The function runs in the forked child, between the fork and the
    exec, so it does the least it can: two system calls and nothing else.
    """
    procs = str(boundary.procs)

    def place() -> None:
        fd = os.open(procs, os.O_WRONLY)
        try:
            os.write(fd, b"0")
        finally:
            os.close(fd)

    return place


def _unified_mount() -> Path | None:
    """Where the unified cgroup v2 hierarchy is mounted, when it is."""
    try:
        raw = Path("/proc/self/mountinfo").read_text()
    except OSError:
        return None
    for line in raw.splitlines():
        left, _, right = line.partition(" - ")
        if not right or right.split(" ", 1)[0] != "cgroup2":
            continue
        fields = left.split()
        if len(fields) < 5:
            continue
        return Path(fields[4].replace("\\040", " "))
    return None


def _own_cgroup(mount: Path) -> Path | None:
    """The directory of the unified hierarchy this process belongs to."""
    try:
        raw = Path("/proc/self/cgroup").read_text()
    except OSError:
        return None
    for line in raw.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        # An empty controller list is the UNIFIED hierarchy: the others are
        # the named hierarchies of a hybrid host.
        if parts[1]:
            continue
        return mount / parts[2].lstrip("/")
    return None
