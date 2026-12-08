"""The Linux backend: how a child is started, owned, stopped and reaped here.

Everything that is the operating system's lives in this module: the
ownership boundary a strategy needs, the spawn that puts the child inside
it, the signals that strategy is allowed to send, the questions that have to
be asked of a boundary, and the removal of the boundary at the end. The
runner above ASKS this module questions instead of calling the operating
system itself, so the orchestration stays in one place.

THE PACKAGE SUPPORTS LINUX ALONE, and this module is the whole of its
platform story. There is no registry of backends, no plugin discovery and no
second platform waiting to be implemented: a second platform would be a
second module, and until there is one this module is one module.

THE OWNERSHIP BOUNDARY IS A CGROUP v2 (ADR 0009). A process group is a
group, and a descendant can leave a group - `setsid()` and `setpgid()` are
ordinary calls. A cgroup is a property of the PROCESS: every descendant
inherits it, and neither of those calls moves a process out of it. So the
tree strategy owns a cgroup and not a group, and the direct-child strategy
owns neither: it signals one process and promises nothing about the rest.

THERE IS NO FALLBACK. When the boundary cannot be created the spawn is
REFUSED, because a weaker mechanism wearing the promise's words is worse
than a refusal the caller can see.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import trio

from .command import CommandSpec
from .supervision import (
    DirectChild,
    OwnedProcessTree,
    ProcessPolicy,
    StreamMode,
    TerminationStrategy,
)

__all__ = [
    "Boundary",
    "Capabilities",
    "CgroupSupport",
    "OwnershipUnavailable",
    "Spawned",
    "capabilities",
    "cgroup_support",
    "create_boundary",
    "placement",
]

#: How long the survivors of the force kill are given to be gone.
#:
#: The force kill is SIGKILL, and SIGKILL is not a negotiation: a process
#: that is still there after it was asked to die is a process that has to be
#: given a moment to leave the process table. The window is bounded, so the
#: cleanup cannot run for ever.
FORCE_WAIT = 2.0

#: How long the parent is given to be reaped after the tree was stopped.
REAP_WAIT = 1.0

#: How long the boundary is given to be empty before it is removed.
CLEANUP_WAIT = 1.0

#: How often the boundary is looked at while it is waited for.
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
    mechanism: the owned tree is a cgroup v2 boundary and the direct child
    is a single process, and the two make different promises.
    """
    if isinstance(strategy, OwnedProcessTree):
        return Capabilities(
            mechanism="cgroup_v2_ownership_boundary",
            stops_descendants=True,
            limits=(
                "the boundary needs a Linux runtime with a writable cgroup v2 "
                "hierarchy: without one the spawn is REFUSED, and there is no "
                "weaker fallback",
                "a member that changed its credentials may be beyond the caller's "
                "rights, and the signal does not take",
                "a process that a privileged helper moved into another cgroup has "
                "left the boundary",
                "the boundary is removed only when it is empty",
            ),
        )
    if isinstance(strategy, DirectChild):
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


class BoundaryNotEmpty(RuntimeError):
    """The boundary still holds a process, so it could not be removed.

    The kernel refuses to take a cgroup away from the processes inside it,
    and that refusal is the point. The error carries the boundary and the
    pids that are still in it, so the caller can see WHAT survived and can
    stop it itself - the boundary is still there, and it is still ours.
    """

    def __init__(self, boundary: Boundary, pids: tuple[int, ...]) -> None:
        super().__init__(
            f"the ownership boundary {boundary.path} still holds {len(pids)} "
            f"process(es): {', '.join(str(pid) for pid in pids)}"
        )
        self.boundary = boundary
        self.pids = pids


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

    The boundary is also an IDENTITY that cannot be reused: the operating
    system hands a pid to somebody else as soon as the process is gone, but
    a directory this invocation created stays this invocation's until it is
    removed. So the signals below cannot land on a stranger, and no pid
    reuse can turn them into an accident.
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

        A ZOMBIE is still a member: it is a process that ended and was not
        reaped, and it is inside the boundary until the reaping happens.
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
    probe = own / f"{_LABEL}-probe-{os.getpid()}-{uuid.uuid4().hex[:_RANDOM]}"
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
    It opens its OWN descriptor and writes to it, so the write cannot land
    at the wrong offset of a shared file description - and the descriptor
    is closed again, so the command does not inherit it.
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


@dataclass(frozen=True, slots=True)
class Spawned:
    """A child that was started, and the boundary it belongs to.

    The boundary is there for the tree strategy and is nothing for the
    direct child: a strategy that owns no boundary has none to report.
    """

    process: trio.Process
    boundary: Boundary | None = None


async def spawn(
    command: CommandSpec, policy: ProcessPolicy, *, want_stdin: bool = False
) -> Spawned:
    """Start the child the way the strategy promised.

    THE TREE STRATEGY CREATES THE BOUNDARY FIRST and hands the placement
    to the spawn: the child moves itself into the boundary between the
    fork and the exec, so the command never runs outside it - not even
    for the moment between the two. The direct-child strategy creates no
    boundary and takes no new session: a boundary it did not ask for is a
    promise it does not make.

    A spawn that fails leaves nothing behind: the boundary is removed
    again, and an empty boundary is removed by anyone.
    """
    boundary: Boundary | None = None
    options: dict[str, Any] = {}
    if isinstance(policy.strategy, OwnedProcessTree):
        boundary = create_boundary()
        options["preexec_fn"] = placement(boundary)
        options["start_new_session"] = True
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE if want_stdin else subprocess.DEVNULL,
        **_streams(policy.streams),
    }
    kwargs.update(options)
    if command.cwd is not None:
        kwargs["cwd"] = str(command.cwd)
    if command.env is not None:
        kwargs["env"] = dict(command.env)
    if command.pass_fds:
        kwargs["pass_fds"] = command.pass_fds
    try:
        process = await trio.lowlevel.open_process(list(command.argv), **kwargs)
    except BaseException:
        if boundary is not None:
            with contextlib.suppress(OSError):
                boundary.remove()
        raise
    return Spawned(process=process, boundary=boundary)


def _streams(streams: StreamMode) -> dict[str, Any]:
    """The pipe options a stream mode needs.

    `INHERITED` is the child's own stdout and stderr - nothing is
    captured, so nothing can be capped. `CAPTURED` keeps the two apart.
    `MERGED` sends stderr into stdout, so the child's output is ONE
    interleaved log.
    """
    if streams is StreamMode.INHERITED:
        return {"stdout": None, "stderr": None}
    if streams is StreamMode.CAPTURED:
        return {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    return {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}


async def stop_tree(
    boundary: Boundary, grace: float, leader: int, *, leader_running: bool = True
) -> None:
    """Ask the whole tree to end, wait the grace, and kill what is left.

    THE GRACE IS THE TREE'S. The whole window passes, whatever the parent
    does: a parent that ends the moment it is asked leaves a descendant
    that is shutting itself down cleanly, and the descendant is what the
    grace is for. A parent that had already exited on its own - and left a
    descendant holding the pipe - is the case this library cares about
    most, and the grace is what it gets.

    A grace of zero is the HARD STOP the caller asked for: the tree is
    killed and never asked.

    `leader_running` says whether the parent is still alive. A boundary
    that holds nothing but a parent that has already ended is a tree that
    is over: there is nobody to ask and nobody to kill, and the grace is
    not spent on an empty boundary.

    The parent is not reaped here: a parent that ended is a zombie until
    it is reaped, and a zombie is still in the boundary. It is waited for
    as the leader it is, and everything else in the boundary is a
    descendant that is still working.
    """
    if not leader_running and not _others(boundary, leader):
        return
    if grace > 0:
        boundary.signal(signal.SIGTERM)
        await trio.sleep(grace)
    boundary.kill_all()
    with trio.move_on_after(FORCE_WAIT):
        while _others(boundary, leader):
            await trio.sleep(_TICK)


def _others(boundary: Boundary, leader: int) -> tuple[int, ...]:
    """The members of the boundary that are not the leader we are waiting for.

    The leader that ended is a ZOMBIE until it is reaped, and a zombie is
    still in the boundary: it is the parent the run has not reaped yet,
    and it is not a descendant that is still working.
    """
    return tuple(pid for pid in boundary.members() if pid != leader)


async def close_boundary(boundary: Boundary, budget: float = CLEANUP_WAIT) -> None:
    """Wait for the boundary to be empty, and remove it.

    The boundary is removed only when it is empty: the kernel refuses to
    take a cgroup away from the processes inside it, and that refusal is
    the point. A boundary that is not empty in time is a CLEANUP ERROR,
    and not a tree that was stopped.
    """
    with trio.move_on_after(budget):
        while boundary.members():
            await trio.sleep(_TICK)
    pids = boundary.members()
    if pids:
        raise BoundaryNotEmpty(boundary, pids)
    boundary.remove()


def stop_direct_child(process: trio.Process) -> None:
    """Signal the direct child, and only the direct child.

    The signal is best effort: a child this user may not be able to signal
    refuses it, and the caller is handed the child rather than a promise
    that cannot be kept. No group and no boundary is ever signalled here.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        process.kill()


def exit_status(process: trio.Process) -> int | None:
    """The child's own exit status, or `None` while it is still running.

    The status is the child's own: a child that was reaped by somebody
    else has no status this process may report, and a child that is still
    running has not chosen one.
    """
    return process.returncode


def is_running(process: trio.Process) -> bool:
    """Is the child still running?"""
    return process.returncode is None
