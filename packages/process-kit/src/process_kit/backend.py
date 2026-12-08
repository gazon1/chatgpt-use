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

AND THE BOUNDARY IS NOT A LICENSE TO SIGNAL BY NUMBER. A cgroup identifies
a SET of processes, and the numbers in `cgroup.procs` are numbers: a number
that was read a moment ago may belong to another process by the time the
signal goes out. So every signal here is addressed by a PIDFD - a
descriptor that refers to the PROCESS and not to its number - and the
process behind the descriptor is checked to be inside the boundary before
the signal is sent. The number is never the identity.

AND THE WHOLE TREE IS KILLED BY THE KERNEL, NOT BY A SWEEP. The kernel's
own `cgroup.kill` stops a cgroup in ONE write, and it does not miss a
process that is on its way in. A sweep of the members, one process at a
time, is a different mechanism with a different promise, and it is not the
one this boundary was made for: so a host whose kernel has no `cgroup.kill`
(Linux 5.14 and newer) is NOT given a weaker tree - the tree strategy is
REFUSED there, and the direct-child strategy keeps working, because it
promises nothing about descendants.

THE CHILD IS PLACED BY THE PARENT, NOT BY A CALLBACK AFTER THE FORK. The
child is a small LAUNCHER that waits on a pipe; the parent moves it into
the boundary and only then lets it go, and the launcher executes the user's
command. So the user's command never runs outside the boundary, and the
fork itself runs no Python code at all - which is what a library that is
called from a threaded server needs.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import select
import signal
import subprocess
import sys
import uuid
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
    "BoundaryNotEmpty",
    "BoundaryUnreadable",
    "Capabilities",
    "CgroupSupport",
    "KillFailed",
    "OwnershipUnavailable",
    "SpawnReport",
    "Spawned",
    "capabilities",
    "cgroup_support",
    "create_boundary",
    "has_exited",
    "parse_mounts",
    "read_spawn_report",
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
    is a single process, and the two make different promises. For the tree
    the report also says what THIS host offers - whether a boundary can be
    created here at all, and whether the kernel has `cgroup.kill`.
    """
    if isinstance(strategy, OwnedProcessTree):
        support = cgroup_support()
        limits = [
            "the boundary needs a Linux runtime with a writable cgroup v2 "
            "hierarchy: without one the spawn is REFUSED, and there is no "
            "weaker fallback",
            "a member that changed its credentials may be beyond the caller's "
            "rights, and the signal does not take",
            "a process that a privileged helper moved into another cgroup has left the boundary",
            "the boundary is removed only when it is empty",
        ]
        if not support.available:
            limits.insert(0, f"this host cannot provide the boundary: {support.reason}")
        elif not support.kill_supported:
            reason = support.kill_reason or (
                "this kernel has no cgroup.kill (Linux 5.14 and newer)"
            )
            limits.append(
                f"the tree cannot be stopped as a whole on this host: {reason}: the "
                "spawn is REFUSED here, and no weaker mechanism is used instead"
            )
        return Capabilities(
            mechanism="cgroup_v2_ownership_boundary",
            stops_descendants=True,
            limits=tuple(limits),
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

#: The escapes the kernel uses in the mount table and in the cgroup names.
#:
#: A space is written as `\040`, a tab as `\011`, a newline as `\012` and a
#: backslash as `\134`. They are decoded in ONE pass, so a path that really
#: contains the four characters `\040` is not decoded twice.
_ESCAPES = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
_ESCAPE_RE = re.compile(r"\\([0-9]{3})")


def _unescape(text: str) -> str:
    """Decode the escapes the kernel writes into the paths it reports."""
    return _ESCAPE_RE.sub(lambda match: _ESCAPES.get(match.group(1), match.group(0)), text)


class OwnershipUnavailable(RuntimeError):
    """The ownership boundary cannot be created on this host.

    The tree strategy REFUSES the spawn when this is raised. There is no
    fallback to a process group: a fallback that keeps the promise's words
    and drops its meaning is worse than a refusal, because the caller
    cannot see it.
    """


class BoundaryUnreadable(RuntimeError):
    """The boundary could not be read, and that is not the same as empty.

    A boundary that cannot be read is a boundary whose contents are UNKNOWN,
    and an unknown boundary is not an empty one: a cleanup that reported an
    empty boundary it never read would be reporting a success it did not
    observe. So the read fails loudly, and the failure is a cleanup error.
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


class KillFailed(RuntimeError):
    """The kernel refused to kill the boundary, and nothing was done instead.

    The kernel's own `cgroup.kill` is the mechanism that kills a whole
    cgroup in ONE write, and it handles the processes that are on their way
    in. When that write FAILS, the tree is not killed by hand: a per-process
    sweep is not the same mechanism, and pretending it is would be the exact
    promise the boundary was made to keep. So the cleanup fails, and says so.
    """


@dataclass(frozen=True, slots=True)
class CgroupSupport:
    """What this host offers for the ownership boundary.

    - `available` says whether a boundary can be created at all.
    - `reason` says why it cannot, in words a caller can act on.
    - `kill_supported` says whether the kernel has `cgroup.kill` - the
      interface that kills a whole cgroup in one write. It needs Linux
      5.14 or newer, and without it the TREE is not provided on this host:
      a sweep of the members, one process at a time, is a different
      mechanism with a different promise, and it is not the one the
      boundary was made for.
    - `kill_reason` says why the kill is not available, in words: the file
      may be missing, and it may be there and not writable. The second is
      the dangerous one, because a check that only looks at the file would
      say yes to a kill that cannot be written at the moment it is needed.
    - `root` is the directory of the cgroup this process belongs to, where
      the boundaries are created.
    - `cgroup_path` is the name the kernel gives that cgroup, the one
      `/proc/<pid>/cgroup` shows for a process in it.
    """

    available: bool
    reason: str
    kill_supported: bool
    root: Path | None = None
    cgroup_path: str | None = None
    kill_reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.available, bool):
            raise ValueError("the availability is a yes or a no")
        if not isinstance(self.reason, str):
            raise ValueError("the reason is a string")
        if not isinstance(self.kill_supported, bool):
            raise ValueError("the kill support is a yes or a no")


@dataclass(frozen=True, slots=True)
class Mount:
    """Where the unified hierarchy is mounted, and what of it is exposed.

    - `root` is the part of the hierarchy the mount exposes: the ROOT of the
      mount, in the hierarchy's own terms.
    - `mountpoint` is where it is mounted in this namespace.

    The two are not the same path, and the difference matters: a subtree
    that is mounted somewhere else, or a cgroup namespace that shows only a
    part of the hierarchy, has a root that is not `/`. A cgroup path from
    `/proc/<pid>/cgroup` is relative to the ROOT of the hierarchy, so it
    has to be made relative to the mount's root before it can be joined to
    the mount point.
    """

    root: str
    mountpoint: Path

    def directory_of(self, cgroup_path: str) -> Path | None:
        """Where the cgroup of this name is inside the mount.

        `cgroup_path` is the name the kernel gives the cgroup - the one in
        `/proc/<pid>/cgroup`. It is relative to the root of the hierarchy,
        and the mount may expose only a part of the hierarchy, so the part
        the mount does not expose is cut off before the name is joined to
        the mount point.
        """
        relative = cgroup_path
        root = self.root.rstrip("/")
        if root:
            if relative == root:
                relative = ""
            elif relative.startswith(root + "/"):
                relative = relative[len(root) :]
            else:
                # The mount exposes a PART of the hierarchy, and this cgroup
                # is not in that part: it is not visible here, and there is
                # no honest path to it.
                return None
        return self.mountpoint / relative.lstrip("/")


def parse_mounts(text: str) -> tuple[Mount, ...]:
    """Every unified cgroup v2 mount of the mount table, in the order of it.

    The mount table has two fields that matter here and the parser keeps
    BOTH: the ROOT of the mount - the part of the hierarchy it exposes - and
    the MOUNT POINT, where that part is visible in this namespace. A parser
    that keeps only the mount point gets the bind-mounted and the namespaced
    cases wrong.

    The field separator is the standalone `-` between the optional fields
    and the filesystem type; the optional fields never are one.
    """
    mounts: list[Mount] = []
    for line in text.splitlines():
        fields = line.split(" ")
        if len(fields) < 7:
            continue
        try:
            separator = fields.index("-")
        except ValueError:
            continue
        if separator + 1 >= len(fields) or fields[separator + 1] != "cgroup2":
            continue
        # (1) id (2) parent (3) major:minor (4) root (5) mount point
        # (6) options (7) optional fields... - (8) type (9) source (10) options
        mounts.append(Mount(root=_unescape(fields[3]), mountpoint=Path(_unescape(fields[4]))))
    return tuple(mounts)


def parse_mountinfo(text: str, cgroup_path: str | None = None) -> Mount | None:
    """The unified cgroup v2 mount to use, if this host has one.

    A host may mount the unified hierarchy more than once - a bind of a
    subtree next to the whole thing, a namespace that shows a part of it -
    and the FIRST one is not necessarily the one this process belongs to.
    When the cgroup of this process is known, the mount that is used is the
    one that EXPOSES it, and the most specific of those: the mount with the
    longest root, because the root is how much of the hierarchy the mount
    shows, and the more of it the mount shows the less of the path has to be
    guessed.

    Without the cgroup of this process there is nothing to choose by, and
    the first mount of the table is the answer - the caller that has no
    membership to place is asking a different question.
    """
    mounts = parse_mounts(text)
    if not mounts:
        return None
    if cgroup_path is None:
        return mounts[0]
    best: Mount | None = None
    for mount in mounts:
        if mount.directory_of(cgroup_path) is None:
            continue
        if best is None or len(mount.root) > len(best.root):
            best = mount
    return best


@dataclass(frozen=True, slots=True)
class Boundary:
    """One invocation's ownership boundary: a cgroup v2 directory.

    A cgroup is a property of the PROCESS and not of the group it belongs
    to: every descendant inherits it, and neither `setsid()` nor
    `setpgid()` moves a process out of it. That is the whole reason this
    boundary exists - a process group is a group, and a descendant can
    leave a group.

    The boundary is also a PLACE that stays this invocation's: a directory
    this invocation created is not taken away until it is removed, and it
    is not removed while a process is inside it. That is not a shield
    against the reuse of a NUMBER - the operating system hands a pid to
    somebody else as soon as the process is gone - so the signals below do
    not use numbers as identities: they use descriptors, and the process
    behind a descriptor is checked against this boundary first.

    `cgroup_path` is the name the KERNEL gives this cgroup - the one
    `/proc/<pid>/cgroup` shows for a process inside it. It is what a
    process is checked against before it is signalled: a number in
    `cgroup.procs` is a number, and the number may belong to somebody else
    by the time the signal goes out.
    """

    path: Path
    cgroup_path: str

    @property
    def procs(self) -> Path:
        """The file that lists the processes inside the boundary."""
        return self.path / "cgroup.procs"

    @property
    def events(self) -> Path:
        """The file that says whether the boundary is populated."""
        return self.path / "cgroup.events"

    @property
    def kill(self) -> Path:
        """The file that kills everything inside the boundary, when the
        kernel has it."""
        return self.path / "cgroup.kill"

    @property
    def supports_kill(self) -> bool:
        """Does THIS boundary have the kernel's own kill interface?

        The capability is asked of the object that is used: every boundary
        is asked, not the cgroup of the caller, and a boundary without the
        interface cannot be killed as a whole - which the kill reports.
        """
        return self.kill.exists()

    def members(self) -> tuple[int, ...]:
        """The live processes inside the boundary, as the kernel lists them.

        A ZOMBIE IS NOT A MEMBER. The kernel does not list a process that
        ended and was not reaped: it is still in the cgroup, but it holds no
        resources and it is not running, and the boundary is empty of it as
        far as the kernel is concerned. So this list is the list of the
        processes that are ALIVE in the boundary, and the emptiness of the
        boundary is asked of `cgroup.events` instead.

        A boundary that cannot be READ is not an empty one: the answer is
        unknown, and an unknown answer is a failure, not a fact.
        """
        try:
            raw = self.procs.read_text()
        except FileNotFoundError:
            # The boundary is gone. That IS an established fact: nothing can
            # be inside a boundary that does not exist.
            return ()
        except OSError as error:
            raise BoundaryUnreadable(
                f"the ownership boundary {self.path} could not be read: {error.strerror}"
            ) from error
        pids: list[int] = []
        for line in raw.split():
            try:
                pids.append(int(line))
            except ValueError:
                continue
        return tuple(pids)

    def is_populated(self) -> bool:
        """Does the boundary hold a live process?

        The kernel's own answer, from `cgroup.events`: a cgroup with only a
        zombie in it is NOT populated, and can be removed.
        """
        try:
            raw = self.events.read_text()
        except FileNotFoundError:
            return False
        except OSError as error:
            raise BoundaryUnreadable(
                f"the ownership boundary {self.path} could not be read: {error.strerror}"
            ) from error
        for line in raw.splitlines():
            key, _, value = line.partition(" ")
            if key == "populated":
                return value.strip() == "1"
        raise BoundaryUnreadable(
            f"the boundary {self.path} does not report whether it is populated"
        )

    def is_empty(self) -> bool:
        """Is the boundary empty of live processes?"""
        return not self.is_populated()

    def holds(self, pid: int) -> bool:
        """Is the process with this number inside the boundary?

        The question is asked of the PROCESS, through `/proc`, and not of a
        list the boundary kept: the list is a snapshot, and the process is
        the fact.
        """
        return _cgroup_of(pid) == self.cgroup_path

    def signal(self, sig: int) -> None:
        """Ask every member of the boundary to end.

        Every signal is addressed by a PIDFD: the descriptor refers to the
        process, and the process behind it is checked to be inside the
        boundary before the signal goes out. A number that was read a
        moment ago and given to somebody else is not signalled, because the
        descriptor and the check are about the process and not about the
        number.

        The signal is best effort, and a member that may not be signalled -
        one that changed its credentials - is left alone: the boundary is
        stopped as far as this user's rights reach.
        """
        for pid in self.members():
            self.signal_one(pid, sig)

    def signal_one(self, pid: int, sig: int) -> bool:
        """Signal ONE process, if it is still the one inside the boundary.

        The number is checked twice and the descriptor is the thing that
        carries the identity: the process is read before the descriptor is
        opened, and read again after it was opened. A number that was
        reused in between gives two different answers, and the signal is
        not sent. A process that ended after the descriptor was opened is
        pinned by it, so the signal goes to the process it was opened for
        and to nobody else.
        """
        before = _identity(pid)
        if before is None or before.cgroup != self.cgroup_path:
            return False
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            # The process is gone, or it may not be opened. Either way it is
            # not something this boundary can signal.
            return False
        try:
            after = _identity(pid)
            if after is None or after.starttime != before.starttime:
                # The number was given to somebody else while the descriptor
                # was opened: the descriptor is not the process that was
                # checked, so nothing is signalled.
                return False
            signal.pidfd_send_signal(fd, sig)
            return True
        except OSError:
            return False
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)

    def kill_all(self) -> None:
        """Kill every member of the boundary, and everything that joins it.

        The kernel's own `cgroup.kill` is the mechanism: it kills the whole
        cgroup in ONE write, and it does not miss a process that is on its
        way in.

        THERE IS NO OTHER MECHANISM HERE. A sweep of the members, one
        process at a time, is safe against a reused number and is NOT the
        same thing: a process that forks during the sweep may survive it,
        and the boundary would not be the whole tree any more. So when the
        interface is not there the kill FAILS, and when the write fails the
        kill fails too: nothing is done instead.
        """
        if not self.path.exists():
            # The boundary is gone, and a boundary that is gone holds
            # nothing: there is nothing to kill.
            return
        if not self.supports_kill:
            raise KillFailed(
                f"the boundary {self.path} has no cgroup.kill (Linux 5.14 and "
                "newer): the tree cannot be stopped as a whole on this kernel, "
                "and no weaker mechanism is used instead"
            )
        try:
            fd = os.open(self.kill, os.O_WRONLY)
            try:
                os.write(fd, b"1")
            finally:
                os.close(fd)
        except OSError as error:
            raise KillFailed(
                f"the kernel refused to kill the boundary {self.path}: {error.strerror}"
            ) from error

    def remove(self) -> None:
        """Remove the boundary - and only an EMPTY one may be removed.

        The kernel refuses to remove a cgroup that still holds a process,
        and that refusal is the point: a boundary is not taken away from the
        processes inside it.
        """
        try:
            self.path.rmdir()
        except FileNotFoundError:
            # Somebody removed it already. The boundary is gone, which is
            # what the removal was for.
            return


def _unified_mount(cgroup_path: str | None = None) -> Mount | None:
    """Where the unified cgroup v2 hierarchy is mounted, when it is.

    The mount that is used is the one that exposes the cgroup of this
    process, and not simply the first one in the table: a host may mount
    the hierarchy twice, and the first one may be a bind of a subtree that
    does not hold us at all.
    """
    try:
        raw = Path("/proc/self/mountinfo").read_text()
    except OSError:
        return None
    return parse_mountinfo(raw, cgroup_path)


def _own_cgroup_path() -> str | None:
    """The name the kernel gives the cgroup this process belongs to."""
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
        return parts[2]
    return None


def cgroup_support() -> CgroupSupport:
    """What this host offers for the ownership boundary.

    The question is asked by TRYING: a mount point that is there, a
    directory that may be written and a cgroup that may be created are
    three different things, and the only honest answer is the one the
    kernel gives. The probe creates a cgroup and removes it again, and it
    leaves nothing behind: a probe that could not be removed is litter,
    and a check that leaves litter behind is not a check that passed.
    """
    own_path = _own_cgroup_path()
    if own_path is None:
        return CgroupSupport(
            available=False,
            reason="this process belongs to no cgroup of the unified hierarchy",
            kill_supported=False,
        )
    mount = _unified_mount(own_path)
    if mount is None:
        return CgroupSupport(
            available=False,
            reason="the host has no unified cgroup v2 hierarchy",
            kill_supported=False,
        )
    own = mount.directory_of(own_path)
    if own is None or not own.is_dir():
        return CgroupSupport(
            available=False,
            reason=f"the cgroup of this process ({own_path}) is not visible at {own}",
            kill_supported=False,
        )
    if not os.access(own, os.W_OK | os.X_OK):
        return CgroupSupport(
            available=False,
            reason=f"{own} is not writable by this user",
            kill_supported=False,
        )
    probe = own / f"{_LABEL}-probe-{os.getpid()}-{uuid.uuid4().hex[:_RANDOM]}"
    try:
        probe.mkdir()
    except OSError as error:
        return CgroupSupport(
            available=False,
            reason=f"a cgroup cannot be created under {own}: {error.strerror}",
            kill_supported=False,
        )
    # The capability is asked of a REAL cgroup - the probe is one - and not
    # of the cgroup of the caller: the file that is used is the one inside
    # the boundary that is created.
    #
    # AND THE FILE IS OPENED FOR WRITING. A file that is there and may not
    # be written is not a capability: the kill would fail with EACCES at
    # the moment it is needed, and the preflight would have promised the
    # opposite. The probe opens it and closes it again - the write is what
    # kills, and the open is not a kill.
    kill_reason = ""
    kill_file = probe / "cgroup.kill"
    if not kill_file.exists():
        kill_reason = "this kernel has no cgroup.kill (Linux 5.14 and newer)"
        kill_supported = False
    else:
        try:
            handle = os.open(kill_file, os.O_WRONLY)
        except OSError as error:
            kill_reason = (
                f"the cgroup.kill of a new boundary cannot be opened for writing ({error.strerror})"
            )
            kill_supported = False
        else:
            os.close(handle)
            kill_supported = True
    try:
        probe.rmdir()
    except OSError as error:
        return CgroupSupport(
            available=False,
            reason=(
                f"the probe cgroup {probe} could not be removed ({error.strerror}): "
                "a check that leaves litter behind is not a check that passed"
            ),
            kill_supported=kill_supported,
            kill_reason=kill_reason,
        )
    return CgroupSupport(
        available=True,
        reason="",
        kill_supported=kill_supported,
        root=own,
        cgroup_path=own_path,
        kill_reason=kill_reason,
    )


def create_boundary() -> Boundary:
    """Create the ownership boundary of ONE invocation.

    The boundary is a cgroup v2 directory under the cgroup this process
    belongs to, and its name says who made it. The caller owns it from
    here on: it is removed when the invocation ends, and it is never
    removed while a process is still inside it.

    THE HOST MUST BE ABLE TO STOP THE WHOLE TREE. The kernel's own
    `cgroup.kill` (Linux 5.14 and newer) is what stops a boundary as a
    whole, and a host without it is not given a weaker tree: the boundary
    is refused, and the spawn says why.
    """
    support = cgroup_support()
    if not support.available or support.root is None or support.cgroup_path is None:
        raise OwnershipUnavailable(support.reason)
    if not support.kill_supported:
        raise OwnershipUnavailable(
            "the owned tree cannot be stopped as a whole on this host: "
            f"{support.kill_reason or 'this kernel has no cgroup.kill'}: the tree is "
            "not provided here, and no weaker mechanism is used instead"
        )
    name = f"{_LABEL}-{os.getpid()}-{uuid.uuid4().hex[:_RANDOM]}"
    path = support.root / name
    try:
        path.mkdir()
    except OSError as error:
        raise OwnershipUnavailable(
            f"the ownership boundary could not be created at {path}: {error.strerror}"
        ) from error
    cgroup_path = f"{support.cgroup_path.rstrip('/')}/{name}"
    return Boundary(path=path, cgroup_path=cgroup_path)


def place(boundary: Boundary, pid: int) -> None:
    """Move the process with this number into the boundary.

    The write moves the WRITER, so the parent moves the child by writing
    the child's number into the boundary's `cgroup.procs`. The child is
    alive and blocked on the gate at this moment, so the number is still
    its own: there is nothing to reuse it for.
    """
    with boundary.procs.open("w") as handle:
        handle.write(str(pid))


@dataclass(frozen=True, slots=True)
class _Identity:
    """What tells one process apart from another that had the same number.

    - `starttime` is the moment the process started, in clock ticks since
      the boot: a number and a start time together name ONE process, and
      the kernel never gives the same pair twice.
    - `cgroup` is the name of the cgroup the process is in, or `None` when
      it is in none of the unified hierarchy.
    """

    starttime: int
    cgroup: str | None


def _identity(pid: int) -> _Identity | None:
    """The identity of the process with this number, or `None`.

    `None` means the number belongs to no process right now, or to one the
    kernel will not describe.
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    starttime = _starttime(raw)
    if starttime is None:
        return None
    return _Identity(starttime=starttime, cgroup=_cgroup_of(pid))


def _starttime(stat_line: str) -> int | None:
    """The start time out of a `/proc/<pid>/stat` line.

    The second field is the command, and it is enclosed in brackets and may
    contain spaces and brackets of its own, so the fields are counted from
    the LAST closing bracket: what follows is the state, and the start time
    is the twentieth field after it.
    """
    _, _, rest = stat_line.rpartition(")")
    fields = rest.split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _cgroup_of(pid: int) -> str | None:
    """The name of the cgroup the process with this number is in."""
    try:
        raw = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        return None
    for line in raw.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3 or parts[1]:
            continue
        return parts[2]
    return None


@dataclass(slots=True)
class Spawned:
    """A child that was started, and the boundary it belongs to.

    The boundary is there for the tree strategy and is nothing for the
    direct child: a strategy that owns no boundary has none to report.

    `pidfd` is the descriptor that refers to the CHILD and not to its
    number. It is opened while the child is certainly ours - it was just
    started and nothing has reaped it - and every signal to that child
    goes out through it. A number that was freed and given to somebody
    else cannot be hit through a descriptor.

    `error_fd` is the read end of the pipe the LAUNCHER reports a failed
    execution through. It is there for the tree strategy only: the direct
    child is executed by the spawn itself, and a spawn that cannot execute
    the command says so there and then.
    """

    process: trio.Process
    pidfd: int
    boundary: Boundary | None = None
    error_fd: int | None = None


#: The launcher that waits for the gate and then executes the command.
#:
#: It is a program of its own, and it runs BETWEEN the fork and the exec of
#: the user's command - not between a fork and a Python callback. A
#: `preexec_fn` would run Python code in a child that may have inherited a
#: locked mutex from another thread, and it may hang there for ever. This
#: launcher does a few system calls and nothing else, and it does them in a
#: process that has one thread.
#:
#: The gate is a pipe: the launcher waits for a byte on it, and the parent
#: writes that byte only after the launcher is inside the boundary. If the
#: parent never writes it - or dies before it does - the pipe is closed and
#: the launcher exits without executing anything: the user's command must
#: not run outside the boundary, and a command that never runs is better
#: than a command that runs unowned.
#:
#: The report pipe carries the errno of a failed execution back to the
#: parent, so that a command that cannot be executed is still the spawn
#: failure it has always been, with its errno and its message.
_LAUNCHER = (
    "import os,sys\n"
    "gate=int(sys.argv[1]); report=int(sys.argv[2])\n"
    "try:\n"
    "    released=os.read(gate,1)\n"
    "except OSError:\n"
    "    released=b''\n"
    "if released!=b'1':\n"
    "    try:\n"
    "        os.write(report,b'gate')\n"
    "    except OSError:\n"
    "        pass\n"
    "    os._exit(126)\n"
    "os.set_inheritable(gate,False)\n"
    "os.set_inheritable(report,False)\n"
    "try:\n"
    "    os.execvp(sys.argv[3],sys.argv[3:])\n"
    "except OSError as error:\n"
    "    try:\n"
    "        os.write(report,('%d\\n'%error.errno).encode())\n"
    "    except OSError:\n"
    "        pass\n"
    "    os._exit(126)\n"
)

#: What the launcher writes into the report pipe when the GATE was closed
#: before it was released.
#:
#: The launcher ends with 126 when the gate closes, and 126 is also what it
#: ends with when the command could not be executed. Without a marker the
#: two would be one fact, and a spawn that never ran the command would be
#: reported as a command that chose 126 - an exit status the caller would
#: believe the command had picked.
_GATE_CLOSED = "gate"


def _launcher_argv(command: CommandSpec, gate: int, report: int) -> list[str]:
    """The command line of the launcher: the gate, the report, the command."""
    python = sys.executable or "python3"
    return [
        python,
        "-c",
        _LAUNCHER,
        str(gate),
        str(report),
        *[os.fspath(part) for part in command.argv],
    ]


async def spawn(
    command: CommandSpec, policy: ProcessPolicy, *, want_stdin: bool = False
) -> Spawned:
    """Start the child the way the strategy promised.

    THE TREE STRATEGY CREATES THE BOUNDARY FIRST, and the child is placed
    in it BEFORE it executes the command: the child is a launcher that
    waits on a gate, the parent moves it into the boundary, and only then
    does the gate open. So the user's command never runs outside the
    boundary - not even for the moment between the two - and every
    descendant the command creates inherits it.

    The direct-child strategy creates no boundary, takes no new session and
    executes the command itself: a boundary it did not ask for is a promise
    it does not make.

    A spawn that fails leaves nothing behind: the boundary is removed
    again, and an empty boundary is removed by anyone. EVERYTHING after
    the boundary was created is inside ONE cleanup: a pipe that could not
    be made leaves the boundary behind when the setup is not, and a
    boundary left behind is a directory nobody owns any more.
    """
    boundary: Boundary | None = None
    gate_read = -1
    gate_write = -1
    error_read = -1
    error_write = -1
    options: dict[str, Any] = {}
    argv: list[str] = [os.fspath(part) for part in command.argv]
    try:
        if isinstance(policy.strategy, OwnedProcessTree):
            boundary = create_boundary()
            # The pipes are made ONE at a time, so that a failure of the
            # second one still knows about the first: the descriptors of the
            # first are closed by the cleanup below.
            gate_read, gate_write = _pipe()
            error_read, error_write = _pipe()
            argv = _launcher_argv(command, gate_read, error_write)
            options["pass_fds"] = [*command.pass_fds, gate_read, error_write]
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
        if command.pass_fds and boundary is None:
            kwargs["pass_fds"] = [*command.pass_fds]
        process = await trio.lowlevel.open_process(argv, **kwargs)
    except BaseException:
        _close_fds(gate_read, gate_write, error_read, error_write)
        if boundary is not None:
            with contextlib.suppress(OSError):
                boundary.remove()
        raise
    # The parent's copies of the gate and of the report pipe are closed: the
    # child has its own, and the report pipe has to reach its end when the
    # child executes the command.
    _close_fds(gate_read, error_write)
    try:
        pidfd = os.pidfd_open(process.pid)
    except OSError:
        # THE DESCRIPTOR IS HOW THE CHILD IS SIGNALLED, and a signal BY
        # NUMBER may land on a stranger: the number of a child that was
        # reaped is given to somebody else. So the child is ended here and
        # the spawn fails, rather than a signal that cannot be aimed. The
        # child was just started and nobody has reaped it, so its number
        # is still its own.
        with contextlib.suppress(OSError):
            process.kill()
        with contextlib.suppress(Exception):
            await process.wait()
        _close_fds(gate_write, error_read)
        if boundary is not None:
            with contextlib.suppress(OSError):
                boundary.remove()
        raise
    if boundary is None:
        return Spawned(process=process, pidfd=pidfd)
    try:
        place(boundary, process.pid)
    except OSError as error:
        # The child could not be placed, so the command must not run: the
        # launcher is killed, the gate is never opened, and the boundary is
        # removed again.
        try:
            with contextlib.suppress(OSError):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
            with contextlib.suppress(Exception):
                await process.wait()
        finally:
            _close_fds(gate_write)
            with contextlib.suppress(OSError):
                boundary.remove()
            _close_fds(error_read)
            with contextlib.suppress(OSError):
                os.close(pidfd)
        raise OwnershipUnavailable(
            f"the child could not be placed in the ownership boundary "
            f"{boundary.path}: {error.strerror}"
        ) from error
    # The gate opens: the launcher executes the command now, and the command
    # is inside the boundary.
    #
    # A GATE THAT CANNOT BE OPENED IS A SPAWN THAT FAILED. The write fails
    # when the launcher is gone - it died, or it was stopped - and a
    # launcher that is gone will never execute the command. The failure is
    # NOT hidden: a spawn that reports a child that nobody started is a
    # lie the caller cannot see through.
    try:
        os.write(gate_write, b"1")
    except OSError as error:
        await _abort_spawn(process, pidfd, boundary, gate_write, error_read)
        raise OSError(
            error.errno or errno.EIO,
            f"the launcher of {command.executable} could not be released: {error.strerror}",
        ) from error
    _close_fds(gate_write)
    return Spawned(process=process, pidfd=pidfd, boundary=boundary, error_fd=error_read)


async def _abort_spawn(
    process: trio.Process,
    pidfd: int,
    boundary: Boundary | None,
    *fds: int,
) -> None:
    """End a spawn that failed, and leave nothing behind.

    The child is killed by the descriptor that refers to it, the boundary
    is removed again, and every descriptor of the setup is closed. An empty
    boundary is removed by anybody, so removing it here leaves nothing that
    a later run would have to guess about.
    """
    with contextlib.suppress(OSError):
        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    with contextlib.suppress(Exception):
        await process.wait()
    _close_fds(*fds)
    with contextlib.suppress(OSError):
        os.close(pidfd)
    if boundary is not None:
        with contextlib.suppress(OSError):
            boundary.remove()


def _close_fds(*fds: int) -> None:
    """Close the descriptors that are there, and say nothing about them."""
    for fd in fds:
        if fd < 0:
            continue
        with contextlib.suppress(OSError):
            os.close(fd)


def _pipe() -> tuple[int, int]:
    """A pipe for the gate or for the report.

    The seam exists so that a failure of the SECOND pipe can be tested: the
    first one is already open when the second one is made, and the cleanup
    has to know about it. The pipe is made HERE and not in the middle of
    the setup, because a setup that cannot be tested is a setup that is
    not checked.
    """
    return os.pipe()


@dataclass(frozen=True, slots=True)
class SpawnReport:
    """What the launcher reported about the command it was asked to run.

    - `errno` is the number the operating system gave for a command that
      could not be executed at all.
    - `gate_closed` says the launcher was NEVER RELEASED: the gate was
      closed before the parent opened it, so the command never ran. That is
      a spawn that failed and not a command that chose an exit status, and
      the two must not be reported as one fact.
    """

    errno: int | None = None
    gate_closed: bool = False


def read_spawn_report(fd: int) -> SpawnReport:
    """What the launcher reported, if it reported anything.

    The pipe carries nothing at all when the command was executed: the
    launcher closes its end before it executes, so the read ends at EOF.
    It carries the errno of a failed execution, and it carries the marker
    of a launcher that was never released.
    """
    try:
        raw = os.read(fd, 4096)
    except OSError:
        return SpawnReport()
    text = raw.decode("ascii", "replace").strip()
    if not text:
        return SpawnReport()
    if text == _GATE_CLOSED:
        return SpawnReport(gate_closed=True)
    try:
        return SpawnReport(errno=int(text.splitlines()[0]))
    except ValueError:
        return SpawnReport()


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


async def stop_tree(boundary: Boundary, grace: float) -> None:
    """Ask the whole tree to end, wait the grace, and kill what is left.

    THE GRACE IS THE TREE'S. The whole window passes, whatever the parent
    does: a parent that ends the moment it is asked leaves a descendant
    that is shutting itself down cleanly, and the descendant is what the
    grace is for. A parent that had already exited on its own - and left a
    descendant holding the pipe - is the case this library cares about
    most, and the grace is what it gets.

    THE SWEEP IS CONTINUED. The boundary is looked at again and again while
    the grace passes, and a process that appeared after the first look is
    asked to end as well: a descendant that forks while the tree is being
    stopped is a descendant of the tree, and it is stopped with it.

    A grace of zero is the HARD STOP the caller asked for: the tree is
    killed and never asked.

    The parent is not reaped here: a parent that ended is a zombie until it
    is reaped, and the kernel does not list a zombie as a member of the
    boundary. The reaping is the runner's, and it is a separate fact.
    """
    if grace > 0 and not boundary.is_empty():
        deadline = trio.current_time() + grace
        asked: set[tuple[int, int]] = set()
        while True:
            for pid in boundary.members():
                identity = _identity(pid)
                if identity is None:
                    continue
                key = (pid, identity.starttime)
                if key in asked:
                    continue
                asked.add(key)
                boundary.signal_one(pid, signal.SIGTERM)
            remaining = deadline - trio.current_time()
            if remaining <= 0:
                break
            await trio.sleep(min(_TICK, remaining))
    boundary.kill_all()
    with trio.move_on_after(FORCE_WAIT):
        while not boundary.is_empty():
            await trio.sleep(_TICK)


async def close_boundary(boundary: Boundary, budget: float = CLEANUP_WAIT) -> None:
    """Wait for the boundary to be empty, and remove it.

    The boundary is removed only when it is empty: the kernel refuses to
    take a cgroup away from the processes inside it, and that refusal is
    the point. A boundary that is not empty in time is a CLEANUP ERROR,
    and not a tree that was stopped - and a boundary that could not be READ
    is a cleanup error too, because an unread boundary is not an empty one.
    """
    with trio.move_on_after(budget):
        while not boundary.is_empty():
            await trio.sleep(_TICK)
    if not boundary.is_empty():
        raise BoundaryNotEmpty(boundary, boundary.members())
    boundary.remove()


def stop_direct_child(pidfd: int) -> bool:
    """Signal the direct child, and only the direct child.

    THE SIGNAL GOES OUT BY DESCRIPTOR. The descriptor refers to the
    PROCESS and not to its number, so a number that was freed and given
    to somebody else cannot be hit by accident: the process behind the
    descriptor is the child this library started, whatever happened to
    its number since.

    The signal is best effort: a child this user may not be able to signal
    refuses it, and the caller is handed the child rather than a promise
    that cannot be kept. No group and no boundary is ever signalled here.

    True when the signal went out, False when it did not: a child that
    refused the signal is STILL RUNNING, and the runner must not wait for
    it - the deadline ended the waiting.
    """
    try:
        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
    except OSError:
        return False
    return True


def has_exited(pidfd: int) -> bool:
    """Has the process the descriptor refers to ended?

    The descriptor is POLLABLE: it becomes readable when the process it
    refers to ends. That is a fact about the PROCESS and not about its
    number, and it can be asked without waiting for anything - which is
    what the direct-child strategy needs: the deadline ends the waiting,
    and a child that took the signal is looked at, not waited for.
    """
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    try:
        return bool(poller.poll(0))
    except OSError:
        return False


def close_pidfd(pidfd: int) -> None:
    """Close a descriptor that referred to a child.

    The descriptor is the only thing that keeps the child addressable, so
    it is closed when the child is gone and the caller does not need it
    any more.
    """
    with contextlib.suppress(OSError):
        os.close(pidfd)


def exit_status(process: trio.Process) -> int | None:
    """The child's own exit status, or `None` while it is still running.

    The status is the child's own: a child that was reaped by somebody else
    has no status this process may report, and a child that is still
    running has not chosen one.
    """
    return process.returncode


def is_running(process: trio.Process) -> bool:
    """Is the child still running?"""
    return process.returncode is None
