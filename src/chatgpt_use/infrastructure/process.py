"""What is known about the process a receipt names.

A receipt names the pid that owns it, and a cancel signals that pid. So the
process table has to answer two questions at once — does the pid exist, and
is it the very process that wrote the receipt — and one answer for both is how
a cancel ends up signalling a stranger that inherited the pid (PR #48 review,
round eleven).

The pid alone is not an identity: the operating system reuses pids, and the
next run of `chatgpt-use` may well get the pid of the run before it. The
creation time is what tells the two apart, so the receipt carries it next to
the pid and the owner is `alive` only when both match (PR #48 review, round
twelve, finding 2).

`psutil` reads the process table on every platform, so the project does not
hand-roll `/proc` parsing and `tasklist` calls, and it knows what a zombie
is: a zombie is in the table and does nothing, so it is not an owner that
holds a request.
"""

from __future__ import annotations

import os

import psutil

from ..domain.models import OwnerState

__all__ = ["owner_state", "self_create_time"]

#: The console script our own processes run under.
_PROGRAM = "chatgpt-use"

#: The module form of the same program (`python -m chatgpt_use`).
_MODULE = "chatgpt_use"

#: How far two readings of one process' creation time may differ and still
#: be the same process. The clock resolution of the platform is coarser than
#: this, so a real difference is a different process.
_TOLERANCE = 0.01


def _lookup(pid: int) -> psutil.Process:
    """The process with that pid.

    A seam: the tests put a fake process here instead of a real one.
    """
    return psutil.Process(pid)


def self_create_time() -> float | None:
    """When this process started, or `None` when the platform will not say.

    The receipt carries it next to the pid, so that a later run can tell this
    process from another one that inherited the pid.
    """
    try:
        return psutil.Process(os.getpid()).create_time()
    except psutil.Error:
        return None


def owner_state(pid: int, create_time: float | None = None) -> OwnerState:
    """What is known about the process the receipt names.

    - `alive`: the process that wrote the receipt is still running — the
      same pid and the same creation time;
    - `finished`: it is gone, a zombie, or the pid now belongs to another
      process (the pid was reused);
    - `unknown`: something runs under that pid and it could not be proven to
      be the owner: an old receipt that recorded no creation time, or a
      process we may not read.
    """
    if pid <= 0:
        return OwnerState.finished
    try:
        process = _lookup(pid)
    except psutil.NoSuchProcess:
        return OwnerState.finished
    except psutil.Error:
        return OwnerState.unknown
    try:
        status = process.status()
    except psutil.NoSuchProcess:
        return OwnerState.finished
    except psutil.Error:
        return OwnerState.unknown
    if status == psutil.STATUS_ZOMBIE:
        # A zombie is in the process table and does nothing: a signal to it
        # changes nothing, and a wait on it never ends.
        return OwnerState.finished
    if create_time is None:
        # An old receipt: the pid may have been taken by another run of the
        # same program, so the name alone proves nothing. The request is
        # held (nobody may take one somebody else may be working on), but
        # this process is never signalled.
        return OwnerState.unknown if _is_ours(process) else OwnerState.finished
    try:
        started = process.create_time()
    except psutil.NoSuchProcess:
        return OwnerState.finished
    except psutil.Error:
        return OwnerState.unknown
    if abs(started - create_time) <= _TOLERANCE:
        return OwnerState.alive
    # The pid was reused: the owner is gone, whatever runs under it now.
    return OwnerState.finished


def _is_ours(process: psutil.Process) -> bool:
    """Is this one of our own processes, by the way it was launched?

    The console script (`chatgpt-use ask`) and the module form (`python -m
    chatgpt_use ask`) are ours. A program that merely mentions the name in
    its arguments is not: the name is not an identity.
    """
    try:
        cmdline = process.cmdline()
    except psutil.Error:
        return False
    if cmdline:
        program = os.path.basename(cmdline[0])
        if os.path.splitext(program)[0] == _PROGRAM:
            return True
        if "-m" in cmdline:
            index = cmdline.index("-m")
            if index + 1 < len(cmdline) and cmdline[index + 1].split(".")[0] == _MODULE:
                return True
        return False
    # No command line: the name of the executable is all there is.
    try:
        name = process.name()
    except psutil.Error:
        return False
    return os.path.splitext(name)[0] == _PROGRAM
