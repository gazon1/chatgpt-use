"""What is known about the process a receipt names.

A receipt names the pid that owns it, and a cancel signals that pid. So the
process table has to answer two questions at once — does the pid exist, and
is it our process — and one answer for both is how a cancel ends up
signalling a stranger that inherited the pid (PR #48 review, round eleven).

`psutil` reads the process table on every platform, so the project does not
hand-roll `/proc` parsing and `tasklist` calls, and it knows what a zombie
is: a zombie is in the table and does nothing, so it is not an owner that
holds a request.
"""

from __future__ import annotations

import os

import psutil

from ..domain.models import OwnerState

__all__ = ["owner_state"]

#: The names our own processes run under: the console script and the module.
_OURS = ("chatgpt-use", "chatgpt_use")


def _lookup(pid: int) -> psutil.Process:
    """The process with that pid.

    A seam: the tests put a fake process here instead of a real one.
    """
    return psutil.Process(pid)


def owner_state(pid: int) -> OwnerState:
    """What is known about the process `pid` names.

    - our own running process: `alive`;
    - nothing running under that pid, a zombie, or another program that
      inherited the pid: `finished`;
    - something running that could not be identified: `unknown`.

    Our own process is recognised by its pid, not by its command line: the
    command line depends on how the process was launched, and a relative path
    (`python -m pytest`, `./chatgpt-use`) does not carry our name, which used
    to make us look like a stranger that inherited the pid.
    """
    if pid <= 0:
        return OwnerState.finished
    if pid == os.getpid():
        # This very process: ours, whatever it was launched as.
        return OwnerState.alive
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
    try:
        identity = " ".join(process.cmdline()) or process.name()
    except psutil.NoSuchProcess:
        return OwnerState.finished
    except psutil.AccessDenied:
        # It runs, and we may not look at it: not ours to signal, and not
        # proven gone either.
        return OwnerState.unknown
    except psutil.Error:
        return OwnerState.unknown
    lowered = identity.lower()
    return OwnerState.alive if any(ours in lowered for ours in _OURS) else OwnerState.finished
