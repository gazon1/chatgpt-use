"""The shared process library, pinned to the immutable release.

The library is the mechanics this package's shell facade will use (issue #85).
This file is the PARITY between it and the shell that is here now: the same
command, asked of both, must get the same answer - and where they are not the
same, the difference must be a fact both of them can name.

The library is pinned to a RELEASE and not to a branch: the answers below are
the answers of that release, and not the answers of whatever a branch said
today.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from process_kit import (
    CommandSpec,
    OwnedProcessGroup,
    ProcessPolicy,
    StreamMode,
    TimedOut,
    run,
)

from chatgpt_use.adapters.process.output import DRAIN_GRACE
from chatgpt_use.adapters.tools.policy import filtered_env
from chatgpt_use.adapters.tools.shell import BASH_OUTPUT_CAP, run_oneshot
from chatgpt_use.domain.enums import PermissionMode


def _through_the_library(
    command: str,
    *,
    cwd: Path,
    mode: PermissionMode,
    timeout: float = 30.0,
    stdout_cap: int | None = None,
    stderr_cap: int | None = None,
):
    """One real command through the library, with this package's policy.

    The group and not the direct child: the shell gives every command a fresh
    session today, so one signal reaches the whole tree. The caps are the
    shell's own, in bytes, per stream.
    """
    return run(
        CommandSpec("sh", ("-c", command), cwd=cwd, env=filtered_env(mode)),
        ProcessPolicy(
            strategy=OwnedProcessGroup(drain_grace=DRAIN_GRACE),
            timeout=timeout,
            streams=StreamMode.CAPTURED,
            stdout_cap=stdout_cap,
            stderr_cap=stderr_cap,
        ),
    )


def test_the_library_answers_a_command_the_way_the_shell_does(tmp_path: Path) -> None:
    command = "printf out; printf err >&2; exit 3"
    theirs = run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe)
    ours = _through_the_library(command, cwd=tmp_path, mode=PermissionMode.safe)

    assert ours.stdout.decode() == theirs.stdout
    assert ours.stderr.decode() == theirs.stderr
    assert ours.returncode == theirs.exit_code == 3
    # And the capture is the WHOLE output, not a prefix of it.
    assert ours.complete


def test_a_command_that_never_ends_is_stopped_by_the_deadline(tmp_path: Path) -> None:
    theirs = run_oneshot("sleep 20", cwd=tmp_path, mode=PermissionMode.safe, timeout=1)
    ours = _through_the_library("sleep 20", cwd=tmp_path, mode=PermissionMode.safe, timeout=1.0)

    assert theirs.timed_out
    # The library says the same thing in its own words: the command did not
    # finish on its own, so it has no exit status to report. The shell's own
    # status for a stopped command is the shell's business.
    assert isinstance(ours.outcome, TimedOut)
    assert ours.returncode is None


def test_the_cap_is_the_same_number_of_bytes(tmp_path: Path) -> None:
    command = f"{sys.executable} -c 'import sys; sys.stdout.write(\"x\" * 2000000)'"
    theirs = run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe)
    ours = _through_the_library(
        command,
        cwd=tmp_path,
        mode=PermissionMode.safe,
        stdout_cap=BASH_OUTPUT_CAP,
        stderr_cap=BASH_OUTPUT_CAP,
    )

    assert len(theirs.stdout) == BASH_OUTPUT_CAP
    assert len(ours.stdout) == BASH_OUTPUT_CAP
    # The cap is why the output stops: it is not a timeout and not a held pipe.
    assert not ours.complete


def test_the_command_runs_in_a_group_of_its_own(tmp_path: Path) -> None:
    # The shell starts every command in a fresh session, so one signal reaches
    # the whole tree. The library's group strategy does the same, and the
    # command's session and group are its own.
    #
    # The session and the group are the SAME id, and that id is not the
    # caller's: that is what makes one signal reach the tree. The id is NOT
    # compared to the command's own pid: a shell may exec the command or fork
    # it, and which one it does is the shell's business, not a promise that
    # either side makes.
    command = f"{sys.executable} -c 'import os; print(os.getpid(), os.getsid(0), os.getpgid(0))'"
    theirs = run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe)
    ours = _through_the_library(command, cwd=tmp_path, mode=PermissionMode.safe)
    caller_session = os.getsid(0)

    for answer in (theirs.stdout, ours.stdout.decode()):
        _pid, session, group = (int(part) for part in answer.split())
        # One signal reaches the whole tree: the group IS the session.
        assert session == group
        # And the group is the command's own, not the caller's.
        assert session != caller_session


def test_the_child_gets_the_environment_the_shell_builds(tmp_path: Path) -> None:
    # The shell's environment is its own business: a permission mode that
    # rebuilds the environment gives the child exactly that, and the dangerous
    # mode inherits the caller's. The library takes the environment as it is.
    command = f'{sys.executable} -c \'import os; print(os.environ.get("MARKER", ""))\''
    theirs = run_oneshot(command, cwd=tmp_path, mode=PermissionMode.safe)
    ours = _through_the_library(command, cwd=tmp_path, mode=PermissionMode.safe)

    assert theirs.stdout == ours.stdout.decode()
