"""The contract suite: real child processes, real deadlines, real pipes.

Every case here runs a REAL subprocess. The library's promises are about
what happens to a process - a deadline that stops it, a group that dies with
it, a pipe a descendant holds open - and a mock proves none of them.
"""

from __future__ import annotations

import contextlib
import os
import platform
import selectors
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import process_kit.backend
import process_kit.capture
import process_kit.lifecycle
import process_kit.runner
from process_kit import backend
from process_kit.command import CommandSpec
from process_kit.result import (
    Cancelled,
    Capped,
    CaptureFailed,
    Exited,
    IncompleteCapture,
    LeftRunning,
    RawResult,
    SpawnFailed,
    SpawnFailureKind,
    TimedOut,
)
from process_kit.runner import left_running_of, run, stop_left_running
from process_kit.supervision import DirectChildOnly, OwnedProcessGroup, ProcessPolicy, StreamMode

pytestmark = pytest.mark.os

PYTHON = sys.executable

#: The real `os.kill`, kept before anything patches it: a refusal that
#: called the patched one would call itself.
REAL_OS_KILL = os.kill

#: The real `os.killpg`, kept for the same reason.
REAL_OS_KILLPG = os.killpg

#: A child that writes to both streams and exits.
BOTH = "import sys; sys.stdout.write('out'); sys.stdout.flush(); sys.stderr.write('err')"

#: A child that starts a descendant that LEAVES the group and exits.
LEAVES = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', "
    "'import os, time; os.setsid(); time.sleep(30)']); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush()"
)

#: A child that starts a descendant that LEAVES the group, and waits.
LEAVES_AND_WAITS = (
    "import subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', "
    "'import os, time; os.setsid(); time.sleep(30)']); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush(); time.sleep(30)"
)

#: A child that starts a descendant that holds ONE pipe and exits.
HOLDER_OF_ONE = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
    "stderr=subprocess.DEVNULL); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush()"
)

#: A child that starts a descendant that holds the OTHER pipe - stderr -
#: and exits: stdout reaches its end, and stderr does not.
HOLDER_OF_STDERR = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
    "stdout=subprocess.DEVNULL); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush()"
)

#: A child that starts a descendant and exits, leaving the pipe open.
HOLDER = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush()"
)

#: A child that starts a descendant, records its pid and waits.
SPAWNER = (
    "import subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(p.pid)); sys.stdout.flush(); time.sleep(30)"
)

#: A child that starts a descendant and records BOTH pids: the child itself
#: and the descendant it started - and the SESSION and the GROUP it was
#: started in: the direct-child strategy starts the child as a plain child
#: does, so the two are the caller's, and a strategy that gave the child a
#: session of its own would answer with numbers of its own.
SPAWNER_WITH_BOTH = (
    "import os, subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(f'{os.getpid()} {p.pid} {os.getsid(0)} {os.getpgid(0)}'); "
    "sys.stdout.flush(); time.sleep(30)"
)

#: A child that starts a descendant, records its pid and EXITS: the leader
#: is gone, and the descendant is still there - holding the pipe open.
LEAVES_AND_EXITS = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(p.pid)); sys.stdout.flush()"
)

#: A leader that dies on the SIGTERM and a descendant that does not: the
#: descendant ignores the signal, so the group's SIGTERM does not take it
#: and only the SIGKILL can - and the SIGKILL is the one that is refused.
LEADER_DIES_AND_DESCENDANT_SURVIVES = (
    "import subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', "
    "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(p.pid)); sys.stdout.flush(); "
    "time.sleep(30)"
)

#: A child that exits at once and leaves its pipes open a little longer,
#: through a descendant: the pipe that fails under the reader fails a while
#: AFTER the child is gone. The test that uses it does not depend on how
#: fast the kernel turns an exit into a zombie - and the run has an exit
#: status of its own to report, with a failed capture to report with it.
FAILS_AFTER_THE_CHILD = (
    "import subprocess, sys; "
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.3)']); "
    "sys.exit(0)"
)

#: A child that ends at once and leaves behind a descendant that ignores
#: SIGTERM and holds the pipe: the group outlives the run, and the run has
#: to say so.
OUTLIVED_BY_ITS_GROUP = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', "
    "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "time.sleep(30)']); "
    "sys.stdout.write(str(p.pid)); sys.stdout.flush()"
)

#: A child that starts a descendant that holds the pipe, records its OWN
#: pid and sleeps: the capture cannot finish while the descendant holds the
#: pipe, and the child is still there to be stopped.
CHILD_AND_HOLDER = (
    "import os, subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(os.getpid())); sys.stdout.flush(); time.sleep(30)"
)

#: The same child, and it records the pid of the DESCENDANT as well: the
#: test that uses it has to know that the descendant is gone, and not only
#: that the leader was reaped.
CHILD_AND_HOLDER_PIDS = (
    "import os, subprocess, sys, time; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "open(sys.argv[1], 'w').write(str(os.getpid()) + ' ' + str(p.pid)); "
    "sys.stdout.flush(); time.sleep(30)"
)

#: A child that starts a descendant that closed BOTH pipes it inherited,
#: and exits: the capture finishes, and the descendant is still there -
#: working, and holding nothing.
SILENT_DESCENDANT = (
    "import subprocess, sys; "
    "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], "
    "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
    "open(sys.argv[1], 'w').write(str(p.pid)); sys.stdout.flush()"
)


def group_policy(
    *,
    timeout: float | None = None,
    stdout_cap: int | None = None,
    stderr_cap: int | None = None,
    streams: StreamMode = StreamMode.CAPTURED,
) -> ProcessPolicy:
    """The policy chatgpt-use uses: an owned group, a bounded capture."""
    return ProcessPolicy(
        strategy=OwnedProcessGroup(drain_grace=0.5),
        timeout=timeout,
        streams=streams,
        stdout_cap=stdout_cap,
        stderr_cap=stderr_cap,
    )


def python(code: str, *args: str, **kwargs: object) -> CommandSpec:
    """A command that runs `code` in this interpreter."""
    return CommandSpec(PYTHON, ("-c", code, *args), **kwargs)  # ty: ignore[invalid-argument-type]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def running(pid: int) -> bool:
    """Is the pid a process that RUNS - and not a zombie that waits to be reaped?

    A zombie is dead: it is what a child that ENDED becomes until somebody
    reaps it. The library does not reap the child it hands back - its
    number is what the group is identified by - so a child that was
    stopped and handed back is a zombie, and a zombie is not a process
    that runs.
    """
    try:
        line = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return False
    end = line.rfind(b")")
    if end < 0:
        return False
    fields = line[end + 1 :].split()
    if not fields:
        return False
    return fields[0] not in (b"Z", b"X")


def wait_gone(pid: int, timeout: float = 5.0) -> bool:
    """Wait for a pid to leave the process table."""
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)


def open_descriptors() -> set[int]:
    """The descriptors this process holds, without the one the listing uses.

    The listing opens the directory of the descriptors, and that handle is
    one of them - so it is taken out of the answer, or every listing would
    differ from the one before it.
    """
    directory = os.open("/proc/self/fd", os.O_RDONLY | os.O_DIRECTORY)
    try:
        names = os.listdir(directory)
    finally:
        os.close(directory)
    return {int(name) for name in names} - {directory}


def wait_not_running(pid: int, timeout: float = 5.0) -> bool:
    """Wait for a pid to stop RUNNING - a zombie is not running.

    A process that was killed and whose parent is gone waits to be reaped
    by the init of the host, and how promptly that happens is not the
    library's business - and not the test's either. What the test is
    about is the process that RUNS: a member that was stopped cannot work
    any more, and a zombie that waits to be reaped cannot work either.
    So the question is whether the pid still WORKS, and not whether the
    process table has forgotten it yet.
    """
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        if not running(pid):
            return True
        time.sleep(0.05)
    return not running(pid)


def test_the_argv_boundaries_survive_verbatim() -> None:
    argument = "a b; rm -rf /"
    result = run(python("import sys; sys.stdout.write(sys.argv[1])", argument), group_policy())
    assert result.stdout == argument.encode()
    assert result.outcome == Exited()


def test_the_child_runs_in_the_working_directory_it_was_given(tmp_path: Path) -> None:
    result = run(
        python("import os; print(os.getcwd())", cwd=tmp_path),
        group_policy(),
    )
    assert result.stdout.strip() == str(tmp_path).encode()


def test_an_inherited_environment_is_inherited() -> None:
    result = run(
        python("import os; print(os.environ.get('PATH', '<none>'))"),
        group_policy(),
    )
    assert result.stdout.strip() != b"<none>"


def test_an_empty_environment_is_empty_and_not_the_inherited_one() -> None:
    result = run(
        python("import os; print(os.environ.get('PATH', '<none>'))", env={}),
        group_policy(),
    )
    assert result.stdout.strip() == b"<none>"


def test_an_explicit_environment_is_the_one_that_is_passed() -> None:
    result = run(
        python("import os; print(os.environ.get('MARKER', '<none>'))", env={"MARKER": "yes"}),
        group_policy(),
    )
    assert result.stdout.strip() == b"yes"


def test_the_payload_reaches_the_child_on_stdin() -> None:
    result = run(
        python("import sys; sys.stdout.write(sys.stdin.buffer.read().decode())"),
        group_policy(),
        stdin=b"the payload",
    )
    assert result.stdout == b"the payload"


def test_a_child_without_a_payload_reads_the_empty_device() -> None:
    """No payload and no inheritance: the child sees an EOF at once.

    The empty device is not the caller's stdin: a child that reads it is
    not left waiting for a reader that is never going to come.
    """
    result = run(python("import sys; sys.stdout.write(repr(sys.stdin.read()))"), group_policy())
    assert result.stdout == b"''"


def test_the_child_inherits_the_callers_stdin(tmp_path: Path) -> None:
    """The third stdin state: the child's stdin is the CALLER's own.

    A consumer whose child may read from the caller's stdin - chatgpt-use's
    shell facade does - cannot be ported onto a library that knows only the
    payload and the empty device, so the third state is here and it is
    named.
    """
    path = tmp_path / "inherited.txt"
    path.write_text("the caller's stdin")
    saved = os.dup(0)
    try:
        with path.open("rb") as handle:
            os.dup2(handle.fileno(), 0)
            result = run(
                python("import sys; sys.stdout.write(sys.stdin.read())"),
                group_policy(),
                inherit_stdin=True,
            )
    finally:
        os.dup2(saved, 0)
        os.close(saved)
    assert result.stdout == b"the caller's stdin"


def test_a_payload_and_an_inherited_stdin_are_refused() -> None:
    """One stdin, one source: the two of them together are refused."""
    with pytest.raises(ValueError, match="one stdin"):
        run(
            python("pass"),
            group_policy(),
            stdin=b"the payload",
            inherit_stdin=True,
        )


def test_a_passed_descriptor_is_open_in_the_child(tmp_path: Path) -> None:
    path = tmp_path / "passed.txt"
    path.write_text("through the descriptor")
    fd = os.open(path, os.O_RDONLY)
    try:
        result = run(
            python(
                "import os, sys; os.write(1, os.read(int(sys.argv[1]), 100))",
                str(fd),
                pass_fds=(fd,),
            ),
            group_policy(),
        )
    finally:
        os.close(fd)
    assert result.stdout == b"through the descriptor"


def test_an_inherited_stream_is_not_captured(capfd: pytest.CaptureFixture[str]) -> None:
    result = run(
        python("print('to the terminal')"),
        group_policy(streams=StreamMode.INHERITED),
    )
    assert result.stdout == b""
    assert result.stderr == b""
    assert result.outcome == Exited()
    assert "to the terminal" in capfd.readouterr().out


def test_a_merged_stream_is_one_interleaved_log() -> None:
    result = run(python(BOTH), group_policy(streams=StreamMode.MERGED))
    assert result.stdout == b"outerr"
    assert result.stderr == b""


def test_the_two_streams_stay_apart_when_they_are_captured() -> None:
    result = run(python(BOTH), group_policy())
    assert result.stdout == b"out"
    assert result.stderr == b"err"


def test_both_streams_under_pressure_come_back_whole() -> None:
    code = (
        "import sys; "
        "sys.stdout.buffer.write(b'a' * 200000); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'b' * 200000); sys.stderr.buffer.flush()"
    )
    result = run(python(code), group_policy())
    assert result.stdout_bytes == 200000
    assert result.stderr_bytes == 200000
    assert result.outcome == Exited()


def test_both_streams_under_pressure_at_the_same_time_come_back_whole() -> None:
    """The two streams are drained AT THE SAME TIME, and not one after the other.

    The child writes to stdout and to stderr at once, from two threads, and
    both pipes fill up. A reader that took one pipe to its end before it
    looked at the other one would block the child on the pipe it was not
    reading: the child could not finish, the run would end at the deadline
    and the capture would come back short. Both streams come back whole,
    and the run ends with the child's own exit.
    """
    code = (
        "import sys, threading\n"
        "def w(stream):\n"
        "    chunk = b'x' * 4096\n"
        "    for _ in range(256):\n"
        "        stream.buffer.write(chunk)\n"
        "        stream.buffer.flush()\n"
        "first = threading.Thread(target=w, args=(sys.stdout,))\n"
        "second = threading.Thread(target=w, args=(sys.stderr,))\n"
        "first.start()\n"
        "second.start()\n"
        "first.join()\n"
        "second.join()\n"
    )
    result = run(python(code), group_policy(timeout=10.0))
    assert result.outcome == Exited()
    assert result.stdout_bytes == 256 * 4096
    assert result.stderr_bytes == 256 * 4096


def test_the_cap_stops_the_run_and_keeps_what_fits() -> None:
    code = "import sys; sys.stdout.buffer.write(b'x' * 100000)"
    result = run(python(code), group_policy(stdout_cap=1024))
    assert isinstance(result.outcome, Capped)
    assert result.truncated is True
    assert result.partial is True
    assert result.stdout_bytes <= 1024


def test_the_cap_of_the_stderr_is_the_stderrs_own() -> None:
    """The cap of one stream does not touch the other one.

    The stderr is capped and the stdout is not, and the two are read by two
    pipes with two limits of their own: a reader that applied the stdout's
    cap to the stderr - or the other way round - would truncate a stream
    that was never asked to be truncated.
    """
    code = (
        "import sys; "
        "sys.stdout.buffer.write(b'o' * 100000); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'e' * 100000); sys.stderr.buffer.flush()"
    )
    result = run(python(code), group_policy(stderr_cap=1024))
    assert isinstance(result.outcome, Capped)
    assert result.truncated is True
    assert result.stderr_bytes == 1024
    assert result.stdout_bytes == 100000, "the cap of the stderr touched the stdout"


def test_an_uncapped_capture_keeps_everything() -> None:
    code = "import sys; sys.stdout.buffer.write(b'x' * 100000)"
    result = run(python(code), group_policy())
    assert result.stdout_bytes == 100000
    assert result.outcome == Exited()


def test_a_non_zero_exit_is_reported_as_the_exit_it_is() -> None:
    result = run(python("import sys; sys.exit(3)"), group_policy())
    assert result.outcome == Exited()
    assert result.returncode == 3
    assert result.complete is True


def test_an_exit_status_taken_by_another_reaper_is_not_invented() -> None:
    """A status that somebody else took is not the status 0.

    `Popen.wait()` and `Popen.poll()` turn the `ECHILD` of a child that was
    reaped by somebody else into the status 0 - so a command that failed
    would be reported as a command that succeeded. The status is taken from
    the operating system instead, and a status that is not there any more is
    an error and not a zero.
    """
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(3)"])
    _, status = os.waitpid(child.pid, 0)
    assert os.WEXITSTATUS(status) == 3
    # The child is gone and its status is gone: the process object is told,
    # so that it does not go looking for a status that is not there.
    child.returncode = 3
    with pytest.raises(ChildProcessError):
        process_kit.lifecycle.exit_status(child, True)


def test_a_run_whose_status_was_taken_does_not_say_it_succeeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that cannot know the exit status does not report a success.

    The status is taken right after the runner notices the exit - by
    somebody else. The run cannot say how the child ended, and it says that
    instead of reporting the status 0 that CPython would have made up.
    """
    real_waitid = os.waitid
    real_waitpid = os.waitpid
    stolen: list[int] = []

    def _waitid(idtype: int, pid: int, options: int) -> Any:
        result = real_waitid(idtype, pid, options)
        if result is not None and not stolen:
            # Somebody else takes the status the moment the runner notices
            # the exit: the child is gone, and its exit status is gone too.
            stolen.append(pid)
            real_waitpid(pid, 0)
        return result

    monkeypatch.setattr(os, "waitid", _waitid)
    with pytest.raises(ChildProcessError, match="another reaper"):
        run(python("import sys; sys.exit(3)"), group_policy(timeout=10.0))
    assert stolen, "the status was not taken by anybody"


def test_empty_output_is_empty_and_complete() -> None:
    result = run(python("pass"), group_policy())
    assert result.stdout == b""
    assert result.stderr == b""
    assert result.stdout_bytes == 0
    assert result.complete is True


def test_the_output_is_bytes_and_never_text() -> None:
    """A byte that is not valid UTF-8 survives the run.

    The library never decodes: the consumer chooses its own error policy,
    and a path byte that cannot be decoded must not be dropped on the way
    to a snapshot.
    """
    result = run(python("import sys; sys.stdout.buffer.write(b'\\xff\\xfe')"), group_policy())
    assert result.stdout == b"\xff\xfe"
    assert isinstance(result.stdout, bytes)


def test_the_deadline_stops_the_child_and_ends_the_waiting() -> None:
    started = time.monotonic()
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    assert result.returncode is None
    assert result.stopped is True
    assert time.monotonic() - started < 10


def test_the_cancel_flag_stops_the_child() -> None:
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    result = run(python("import time; time.sleep(30)"), group_policy(), cancelled=flag)
    assert isinstance(result.outcome, Cancelled)
    assert result.stopped is True


def test_a_descendant_that_holds_the_pipe_leaves_the_capture_incomplete() -> None:
    result = run(python(HOLDER), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    assert result.partial is True
    assert result.complete is False
    # The child wrote its descendant's pid before it exited.
    assert result.stdout.strip().isdigit()


def test_a_missing_executable_is_not_a_non_zero_exit() -> None:
    result = run(CommandSpec("there-is-no-such-command"), group_policy())
    assert isinstance(result.outcome, SpawnFailed)
    assert result.outcome.kind is SpawnFailureKind.MISSING_EXECUTABLE
    assert result.returncode is None


def test_a_command_that_cannot_be_executed_is_not_a_missing_one(tmp_path: Path) -> None:
    path = tmp_path / "not-executable"
    path.write_text("#!/bin/sh\necho hi\n")
    path.chmod(0o644)
    result = run(CommandSpec(str(path)), group_policy())
    assert isinstance(result.outcome, SpawnFailed)
    assert result.outcome.kind is SpawnFailureKind.PERMISSION_DENIED
    assert result.outcome.errno is not None


def children_of_this_process() -> set[int]:
    """The pids of the children this process has right now."""
    mine = os.getpid()
    found: set[int] = set()
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            line = Path(f"/proc/{entry.name}/stat").read_bytes()
        except OSError:
            continue
        end = line.rfind(b")")
        if end < 0:
            continue
        fields = line[end + 1 :].split()
        if len(fields) < 2:
            continue
        try:
            parent = int(fields[1])
        except ValueError:
            continue
        if parent == mine:
            found.add(int(entry.name))
    return found


def test_a_spawn_that_failed_leaves_no_child_behind(tmp_path: Path) -> None:
    """A child that never started is a child that is not there.

    The spawn may fail before the child exists - there is no such command,
    the working directory is not there, the file may not be executed - and
    a failure of the setup must not leave a process behind that nobody
    owns. The children of this process are counted before and after, and
    the two must be the same.
    """
    before = children_of_this_process()
    result = run(CommandSpec("there-is-no-such-command"), group_policy())
    assert isinstance(result.outcome, SpawnFailed)
    assert children_of_this_process() == before, "a failed spawn left a child behind"

    result = run(
        CommandSpec(sys.executable, cwd=tmp_path / "there-is-no-such-directory"),
        group_policy(),
    )
    assert isinstance(result.outcome, SpawnFailed)
    assert children_of_this_process() == before, "a failed setup left a child behind"


def test_the_owned_group_takes_the_descendants_with_it(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    result = run(python(SPAWNER, str(pidfile)), group_policy(timeout=1.0))
    assert isinstance(result.outcome, TimedOut)
    pid = int(pidfile.read_text())
    assert wait_gone(pid), "the descendant outlived the group it belonged to"


def _refuse(pid: int, sig: int) -> None:
    """The signal this user may not be able to deliver.

    The stop goes through `os.kill` and NOT through `Popen.kill()`: the poll
    that `Popen.kill()` does first would REAP the leader, and a reaped
    number may be handed to somebody else. So the refusal belongs on the
    call the library actually makes, and only the SIGKILL of the child is
    refused - a signal of zero is the liveness question, and it answers.
    """
    if sig == signal.SIGKILL:
        raise PermissionError(1, "operation not permitted")
    REAL_OS_KILL(pid, sig)


def test_the_direct_child_strategy_never_signals_a_group(tmp_path: Path) -> None:
    """The DESCENDANT of a direct child survives the direct-child stop.

    The direct-child strategy signs the DIRECT CHILD and nothing else: a
    descendant is not signalled, because the signal goes to the number of
    the child and not to a group - and a descendant survives that signal
    whether it shares the child's session or not.

    AND THE CHILD WAS STARTED AS A PLAIN CHILD, which is the other half of
    the same contract: the direct child inherits the caller's session and
    the caller's group, exactly as a plain child does. A strategy that gave
    the child a session of its own would change what the child's number
    MEANS for the caller - the group it leads would be a group of its own -
    and this is the test that says the session and the group are the
    caller's. The numbers the child recorded are the ones it was given, and
    they are compared with the ones this process has.

    AND THE DIRECT CHILD IS STOPPED, which is the other half of the same
    contract: the child is asked to end and it does not run any more. A
    regression that stopped signalling the child would leave it running,
    and the descendant alone would not notice it.

    THE ANSWER COMES AT THE DEADLINE, and the bound says so. A run that
    waited for the child or for the pipe to close would answer a window
    later, and the descendant that holds the pipe would make that window
    long - so the bound is the deadline and a slack, and not a number
    loose enough to hide it. The measurement is the FASTEST OF THREE RUNS,
    for the reason the other timing test gives: the noise of a machine only
    ever ADDS time, and a wait that the strategy does not have would be in
    EVERY run.
    """
    policy = ProcessPolicy(
        strategy=DirectChildOnly(),
        timeout=1.0,
        streams=StreamMode.CAPTURED,
    )
    elapsed: list[float] = []
    runs: list[tuple[RawResult, int, int, int, int]] = []
    for index in range(3):
        pidfile = tmp_path / f"pids-{index}"
        started = time.monotonic()
        result = run(python(SPAWNER_WITH_BOTH, str(pidfile)), policy)
        elapsed.append(time.monotonic() - started)
        assert isinstance(result.outcome, TimedOut)
        leader, descendant, session, group = (int(part) for part in pidfile.read_text().split())
        runs.append((result, leader, descendant, session, group))
    try:
        for _result, leader, descendant, session, group in runs:
            # The child was started as a PLAIN CHILD: it is in the session
            # and the group of the caller, and not in a session and a group
            # of its own. A regression that started it with
            # `start_new_session=True` would take the caller's numbers away
            # from it, and this is the test that says they are the caller's.
            assert session == os.getsid(0), "the direct child was given a session of its own"
            assert group == os.getpgid(0), "the direct child was given a group of its own"
            # The descendant is still alive: the direct child was signalled
            # and nobody else was.
            assert alive(descendant), "the direct-child strategy signalled a process group"
            # AND THE DIRECT CHILD IS STOPPED: the strategy signs the child,
            # and the child is really gone - a run that asked the child to
            # end and left it RUNNING would have stopped nothing. The child
            # is gone, or it is a zombie that waits to be reaped: the
            # library does not reap the child it hands back.
            stop = time.monotonic() + 5.0
            while running(leader) and time.monotonic() < stop:
                time.sleep(0.02)
            assert not running(leader), "the direct child was not stopped"
        # And the answer came AT the deadline: a run that waited for the
        # child or for the pipe the descendant holds would answer later.
        best = min(elapsed)
        assert best < 2.0, f"the run answered {best:.3f}s after the deadline"
    finally:
        for result, _leader, descendant, _session, _group in runs:
            with contextlib.suppress(ProcessLookupError):
                os.kill(descendant, signal.SIGKILL)
            # The direct child itself is the CALLER's now: it was asked to
            # end and the answer came before it was gone, so the caller ends
            # it.
            if result.left_running is not None:
                stop_left_running(result.left_running)


def test_the_readers_are_all_gone_when_the_run_returns() -> None:
    # The threads that are alive BEFORE the run are not the runner's: a
    # thread of another test may end while this one runs, and the count of
    # the threads in the process is not the runner's business. What the
    # runner must not do is LEAVE a thread behind - so the threads that are
    # alive after the run are compared with the ones that were alive before,
    # by identity.
    before = {thread.ident for thread in threading.enumerate()}
    run(python(BOTH), group_policy())
    run(python("import time; time.sleep(30)"), group_policy(timeout=0.3))
    after = {thread.ident for thread in threading.enumerate()}
    assert after <= before, "a reader outlived the run that started it"


def test_the_owned_group_takes_the_descendant_that_held_the_pipe() -> None:
    result = run(python(HOLDER), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    # The child wrote its descendant's pid before it exited.
    pid = int(result.stdout.strip())
    assert wait_gone(pid), "the descendant outlived the run that started it"


def test_the_owned_group_takes_the_descendant_that_closed_the_pipes(
    tmp_path: Path,
) -> None:
    """The capture finishing does not leave the group behind.

    The child ended on its own, and the descendant that outlived it closed
    the pipes it inherited - so the capture finished, and the run was over.
    But the descendant belongs to the group this invocation owns, and a
    group that outlives the run is a group nobody owns: the caller has no
    handle to it and cannot stop it. So the group is settled before the
    run returns, and the descendant does not outlive the run that started
    it.
    """
    pidfile = tmp_path / "pid"
    result = run(python(SILENT_DESCENDANT, str(pidfile)), group_policy(timeout=5.0))
    descendant = int(pidfile.read_text())
    assert isinstance(result.outcome, Exited)
    assert result.left_running is None, "a group that was stopped was handed back"
    assert wait_gone(descendant), "the descendant outlived the run that started it"


def test_the_direct_child_strategy_leaves_that_descendant_alone() -> None:
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=None, streams=StreamMode.CAPTURED)
    result = run(python(HOLDER), policy)
    assert isinstance(result.outcome, IncompleteCapture)
    pid = int(result.stdout.strip())
    try:
        assert alive(pid), "the direct-child strategy signalled a process group"
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_a_descendant_that_holds_the_stdin_pipe_does_not_hang_the_run() -> None:
    started = time.monotonic()
    result = run(python(HOLDER), group_policy(timeout=5.0), stdin=b"x" * 2_000_000)
    assert time.monotonic() - started < 10
    assert isinstance(result.outcome, IncompleteCapture)


def test_a_child_that_exits_without_reading_the_payload_does_not_hang_the_run() -> None:
    result = run(python("pass"), group_policy(), stdin=b"x" * 2_000_000)
    assert result.outcome == Exited()


class _WriteEnd:
    """The write end of a pipe, as the feeder sees it."""

    def __init__(self, fd: int) -> None:
        self._fd = fd

    def fileno(self) -> int:
        return self._fd

    def close(self) -> None:
        os.close(self._fd)


def test_the_writer_writes_one_chunk_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The writer gives the loop its turn back between the chunks.

    The deadline and the cancel flag are looked at IN THE LOOP, so a write
    that takes the whole payload keeps the runner from looking at either
    until the payload is gone.
    """
    chunk = process_kit.capture.CHUNK
    calls: list[int] = []

    def fake_write(fd: int, data: bytes) -> int:
        calls.append(len(data))
        return len(data)

    monkeypatch.setattr(process_kit.capture, "write_chunk", fake_write)
    read_fd, write_fd = os.pipe()
    feeder = process_kit.capture.Feeder(_WriteEnd(write_fd), b"x" * (3 * chunk))
    try:
        feeder.write()
        assert calls == [chunk], "one call writes one chunk"
        assert feeder._offset == chunk
        assert feeder.done is False
    finally:
        feeder.close()
        os.close(read_fd)


def _slow_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the transfer slow, so a write that takes the payload is visible.

    The write is where the payload goes, and the pipe decides how fast that
    is. The runner looks at the deadline and the cancel flag BETWEEN the
    chunks, so a runner that wrote the whole payload in one call would only
    look at them at the end of it.
    """
    real_write = process_kit.capture.write_chunk

    def slow_write(fd: int, data: bytes) -> int:
        time.sleep(0.005)
        return real_write(fd, data)

    monkeypatch.setattr(process_kit.capture, "write_chunk", slow_write)


def test_the_deadline_is_looked_at_between_the_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A payload in flight cannot keep the runner past its deadline."""
    _slow_write(monkeypatch)
    began = time.monotonic()
    result = run(
        python("import sys; sys.stdin.buffer.read()"),
        group_policy(timeout=0.5),
        stdin=b"x" * (16 * 1024 * 1024),
    )
    elapsed = time.monotonic() - began
    assert isinstance(result.outcome, TimedOut)
    # Half a second of deadline, the group's grace to end by itself on top
    # of it, and not the whole transfer on top of that.
    assert elapsed < 1.5


def test_the_cancel_flag_is_looked_at_between_the_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A payload in flight cannot keep the runner past the cancel flag."""
    _slow_write(monkeypatch)
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    began = time.monotonic()
    result = run(
        python("import sys; sys.stdin.buffer.read()"),
        group_policy(),
        cancelled=flag,
        stdin=b"x" * (16 * 1024 * 1024),
    )
    elapsed = time.monotonic() - began
    assert isinstance(result.outcome, Cancelled)
    # The flag, the group's grace to end by itself, and not the whole
    # transfer on top of them.
    assert elapsed < 1.5


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="no /proc on this system")
def test_a_run_stopped_mid_transfer_leaves_no_writer_open() -> None:
    """A write end left open is a descriptor the next run may inherit."""
    before = len(os.listdir("/proc/self/fd"))
    result = run(
        python("import time; time.sleep(30)"),
        group_policy(timeout=0.3),
        stdin=b"x" * 2_000_000,
    )
    assert isinstance(result.outcome, TimedOut)
    assert len(os.listdir("/proc/self/fd")) == before


def test_the_run_leaves_no_thread_of_its_own_behind() -> None:
    # The threads that are alive before the run are not the runner's: one of
    # them may end while the run is going, and the count of the threads in
    # the process is not the runner's business. The runner must not LEAVE a
    # thread behind, so the threads that are alive after are compared with
    # the ones that were alive before, by identity.
    before = {thread.ident for thread in threading.enumerate()}
    run(python(BOTH), group_policy(), stdin=b"payload")
    run(python("import time; time.sleep(30)"), group_policy(timeout=0.3))
    after = {thread.ident for thread in threading.enumerate()}
    assert after <= before, "the run left a thread behind"
    assert [t.name for t in threading.enumerate() if t.name.startswith("process-kit")] == []


def test_a_read_error_is_not_a_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(fd: int) -> bytes:
        raise OSError(5, "input/output error")

    monkeypatch.setattr(process_kit.capture, "read_chunk", broken)
    result = run(python(BOTH), group_policy())
    assert not isinstance(result.outcome, Capped)
    assert result.truncated is False
    # The capture FAILED, and the run says so instead of blaming a limit
    # that was never reached.
    assert isinstance(result.outcome, CaptureFailed)


def test_every_stop_goes_through_the_one_finalization_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timeout, a cancellation, a cap and a failed pipe stop the child once.

    The finalization is ONE path, so every way a run can end cleans up the
    same way: the child is stopped once, and a second stop would be a
    second signal to a child that may already be gone.
    """
    stops: list[int] = []
    real_stop = process_kit.lifecycle.stop

    def _stop(proc: Any, strategy: object, deadline: float) -> bool:
        stops.append(proc.pid)
        return real_stop(proc, strategy, deadline)

    monkeypatch.setattr(process_kit.lifecycle, "stop", _stop)

    def _broken(fd: int) -> bytes:
        raise OSError(5, "input/output error")

    flag = threading.Event()
    threading.Timer(0.2, flag.set).start()
    cases = (
        ("the deadline", python("import time; time.sleep(30)"), group_policy(timeout=0.3), None),
        (
            "the cancel flag",
            python("import time; time.sleep(30)"),
            group_policy(timeout=30.0),
            flag,
        ),
        (
            "the byte cap",
            python(
                "import sys, time; sys.stdout.write('x' * 100000); "
                "sys.stdout.flush(); time.sleep(30)"
            ),
            group_policy(stdout_cap=16),
            None,
        ),
    )
    for name, command, policy, cancel in cases:
        stops.clear()
        run(command, policy, cancelled=cancel)
        assert len(stops) == 1, f"{name} stopped the child {len(stops)} times"

    stops.clear()
    monkeypatch.setattr(process_kit.capture, "read_chunk", _broken)
    run(python(BOTH), group_policy())
    assert len(stops) == 1, "the failed pipe stopped the child a number of times"


def _record_the_backend(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, object]]:
    """Record what the backend really does, at the boundary it does it.

    The ownership checks, the signals that go out to the group and the
    reaping of the leader are the operations the finalization is made of,
    and they are recorded where they happen - in the operating system,
    and not in a mock of the runner that would only prove that the runner
    called itself.
    """
    events: list[tuple[str, object]] = []
    real_ours = process_kit.backend.ours
    real_killpg = os.killpg
    real_waitpid = os.waitpid

    def _ours(proc: Any) -> bool:
        answer = real_ours(proc)
        events.append(("ours", answer))
        return answer

    def _killpg(pgid: int, sig: int) -> None:
        events.append(("signal", sig))
        real_killpg(pgid, sig)

    def _waitpid(pid: int, opts: int) -> tuple[int, int]:
        events.append(("waitpid", opts))
        return real_waitpid(pid, opts)

    monkeypatch.setattr(process_kit.backend, "ours", _ours)
    monkeypatch.setattr(os, "killpg", _killpg)
    monkeypatch.setattr(os, "waitpid", _waitpid)
    return events


def test_the_finalization_is_one_ordered_sequence_of_real_operations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The order of the cleanup is the contract, and it is a real one.

    The group is asked to end, the survivors are killed, and the leader is
    reaped LAST - while its number, and the group it leads, are still ours.
    Every signal goes out right after the ownership was proved.

    The group is killed TWICE: once by the escalation, and once by the hard
    stop that goes out BETWEEN the two looks at the members of the group.
    That hard stop is what catches the child a look cannot see - a member
    that forks while the look is taken leaves a child the look never sees -
    and it is the reason the second look is worth taking at all.
    """
    events = _record_the_backend(monkeypatch)
    began = time.monotonic()
    result = run(python(HOLDER), group_policy(timeout=0.5))
    elapsed = time.monotonic() - began

    assert isinstance(result.outcome, IncompleteCapture)
    signals = [sig for name, sig in events if name == "signal"]
    assert signals == [signal.SIGTERM, signal.SIGKILL, signal.SIGKILL]
    for index, event in enumerate(events):
        if event[0] == "signal":
            assert events[index - 1] == ("ours", True), "a signal went out without the ownership"
    # The leader is reaped last, and a reaping is a wait without WNOHANG.
    reaped = [index for index, event in enumerate(events) if event == ("waitpid", 0)]
    assert reaped, "the leader was never reaped"
    last_signal = max(index for index, event in enumerate(events) if event[0] == "signal")
    assert reaped[-1] > last_signal, "the leader was reaped before the group was settled"
    # The cleanup is inside its budget: the drain grace, the terminate
    # grace and the tail - and not the whole transfer on top of it.
    assert elapsed < 0.5 + 0.5 + 0.5 + 0.2 + 1.0


def test_the_repeated_cleanup_keeps_the_ownership_and_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group that is settled twice is settled lawfully, and only twice.

    The capture that did not finish settles the group a second time, and
    the second contact is the hard stop: the first one already gave the
    group its grace, and the budget is not spent twice. Every signal
    still goes out while the ownership holds.
    """
    events = _record_the_backend(monkeypatch)
    began = time.monotonic()
    result = run(python(LEAVES_AND_WAITS), group_policy(timeout=0.5))
    elapsed = time.monotonic() - began

    assert isinstance(result.outcome, TimedOut)
    signals = [sig for name, sig in events if name == "signal"]
    # The group is asked to end, the survivors are killed, and the group is
    # settled again - the second contact kills what is left and does not
    # ask again: the grace was already spent.
    assert signals[0] == signal.SIGTERM
    assert len(signals) > 1, "the group was settled only once"
    assert signal.SIGTERM not in signals[1:], "the group was asked to end twice"
    for index, event in enumerate(events):
        if event[0] == "signal":
            assert events[index - 1] == ("ours", True), "a signal went out without the ownership"
    # The whole cleanup is inside the budget: the deadline, the grace and
    # the tail.
    assert elapsed < 0.5 + 0.5 + 0.2 + 1.0


def test_the_context_exit_goes_through_the_one_finalization_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that blew up ends where every other run ends.

    A context exit is one of the endings and not a way around them: the
    child is stopped once, the same way, and the error that broke the run
    is the one that travels to the caller.
    """
    stops: list[int] = []
    real_stop = process_kit.lifecycle.stop

    def _stop(proc: Any, strategy: object, deadline: float) -> bool:
        stops.append(proc.pid)
        return real_stop(proc, strategy, deadline)

    def boom(*args: object, **kwargs: object) -> process_kit.runner._Reason:
        raise RuntimeError("the supervisor failed")

    monkeypatch.setattr(process_kit.lifecycle, "stop", _stop)
    monkeypatch.setattr(process_kit.runner, "_wait", boom)
    with pytest.raises(RuntimeError, match="the supervisor failed"):
        run(python("import time; time.sleep(30)"), group_policy(timeout=30.0))
    assert len(stops) == 1, f"the context exit stopped the child {len(stops)} times"


def test_the_context_exit_leaves_no_zombie_behind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The leader is reaped on the way out, and not only on the happy path.

    A child that was killed and not reaped stays in the process table as a
    zombie: it is dead, it holds its number, and nobody is waiting for it.
    The finalization reaps it, so a run that blew up leaves no more behind
    than a run that finished.
    """
    pidfile = tmp_path / "child.pid"

    def boom(*args: object, **kwargs: object) -> process_kit.runner._Reason:
        # Long enough for the child to record what it was.
        time.sleep(0.5)
        raise RuntimeError("the supervisor failed")

    monkeypatch.setattr(process_kit.runner, "_wait", boom)
    code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(30)"
    with pytest.raises(RuntimeError):
        run(python(code, str(pidfile)), group_policy(timeout=30.0))
    pid = int(pidfile.read_text())
    # A reaped child is not in the process table at all - not even as a
    # zombie, which is a child that was killed and never waited for.
    assert not Path(f"/proc/{pid}").exists()


def test_a_cleanup_that_failed_leaves_no_zombie_behind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A cleanup that stumbled still reaps the leader it can.

    The stages of the cleanup are guarded, and a stage that fails does not
    hide the leader: a child that is gone and not reaped stays behind as a
    zombie, and a failed cleanup is not a reason to leave one behind.
    """
    pidfile = tmp_path / "child.pid"

    def boom(*args: object, **kwargs: object) -> tuple[None, bool, bool]:
        # Long enough for the child to end on its own: the leader is gone
        # and unreaped when the cleanup fails.
        time.sleep(0.5)
        raise RuntimeError("the cleanup failed")

    monkeypatch.setattr(process_kit.lifecycle, "settle", boom)
    code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(0.1)"
    with pytest.raises(RuntimeError, match="the cleanup failed"):
        run(python(code, str(pidfile)), group_policy(timeout=30.0))
    pid = int(pidfile.read_text())
    # A reaped child is not in the process table at all - not even as a
    # zombie, which is a child that was killed and never waited for.
    assert not Path(f"/proc/{pid}").exists()


def test_the_cap_keeps_exactly_the_cap() -> None:
    code = "import sys; sys.stdout.buffer.write(b'x' * 100000)"
    result = run(python(code), group_policy(stdout_cap=1024))
    assert isinstance(result.outcome, Capped)
    assert result.stdout_bytes == 1024


def test_the_cap_that_stopped_the_child_says_so() -> None:
    code = (
        "import sys, time; "
        "sys.stdout.buffer.write(b'x' * 100000); sys.stdout.buffer.flush(); "
        "time.sleep(30)"
    )
    result = run(python(code), group_policy(stdout_cap=1024))
    assert isinstance(result.outcome, Capped)
    assert result.returncode is None
    assert result.stopped is True


def test_a_cap_the_child_reached_on_its_own_stopped_nothing() -> None:
    """The child finished first, so the cap stopped nothing.

    The order is the child's doing and not the scheduler's: it exits at
    once, and a DESCENDANT writes the bytes a moment later - so the runner
    sees the exit first and the cap during the drain.
    """
    code = (
        "import subprocess, sys; "
        'subprocess.Popen([sys.executable, "-c", '
        '"import sys, time; time.sleep(0.2); sys.stdout.buffer.write(bytes(100000))"]); '
        "sys.exit(0)"
    )
    result = run(python(code), group_policy(stdout_cap=1024))
    assert isinstance(result.outcome, Capped)
    assert result.returncode == 0
    assert result.stdout_bytes == 1024
    # The child had already finished, so nobody stopped it.
    assert result.stopped is False


@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_the_direct_child_strategy_does_not_wait_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline ends the WAITING, and nothing after it may add a second.

    A child this user may not be able to signal - a `sudo` that changed
    the uid - refuses the signal. The answer still comes back when the
    deadline arrives, and the child is handed back instead of being lost:
    the caller owns it and can stop it.

    THIS IS THE REFUSAL PATH THROUGH THE COMPLETE RUNNER, and not a mocked
    one: the signal the library really sends is refused by the operating
    system, and the whole run - the deadline, the stop, the hand back - is
    measured around it. The child holds the captured pipe open for the
    whole of its life, so a runner that waited for the pipe to close would
    be waiting for the child to end: the bound below would be broken by
    exactly the change it pins.

    The child is left running, so Python warns that a subprocess is still
    running when it is collected - which is exactly what this strategy
    promises, and the reason the warning is ignored here.
    """
    monkeypatch.setattr(os, "kill", _refuse)
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=0.5, streams=StreamMode.CAPTURED)
    began = time.monotonic()
    result = run(python("import time; time.sleep(30)"), policy)
    elapsed = time.monotonic() - began
    assert isinstance(result.outcome, TimedOut)
    # Half a second of deadline, and no second of waiting after it.
    assert elapsed < 1.0
    # The signal did not take, so the child is the caller's now.
    assert result.left_running is not None
    assert alive(result.left_running.pid)
    # Nothing was stopped: the runner tried and the child is still there.
    assert result.stopped is False
    # And the caller can end it, through the public API - the signal the
    # runner could not deliver is delivered now, because the child is the
    # caller's and the handle holds it.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(result.left_running.pid)


@pytest.mark.filterwarnings("ignore::ResourceWarning")
def test_the_owned_group_hands_back_the_group_it_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group that refused the signal is handed back as a group.

    The ownership of the group is the LIBRARY'S knowledge, not the
    caller's: the handle is closed, and the library is the one that stops
    the group it created.
    """
    monkeypatch.setattr(process_kit.lifecycle, "kill_group", lambda proc, grace: None)
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is not None
    assert not hasattr(result.left_running, "owns_group")
    assert alive(result.left_running.pid)
    # The group is stopped for real now: the run could not stop it, and the
    # handle is the caller's chance to.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(result.left_running.pid)


def test_a_child_that_took_the_signal_is_not_handed_back() -> None:
    """A child that died is not a child the caller has to clean up."""
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is None
    assert result.stopped is True


def _refuse_the_group(pgid: int, sig: int) -> None:
    """The signal the operating system refuses to deliver to the group.

    A member of the group that changed its credentials is beyond the rights
    of the caller, and a group in which NOTHING may be signalled is refused
    as a whole. The library cannot stop such a group, and it must not say
    that it stopped it.
    """
    raise PermissionError(1, "operation not permitted")


def _refuse_the_child(pid: int, sig: int) -> None:
    """The signal the operating system refuses to deliver to the child.

    The group kill is refused AND the child itself cannot be signalled:
    the leader is still there when the run ends, so the handle stands for
    the CHILD and not for the group.
    """
    raise PermissionError(1, "operation not permitted")


def _refuse_the_kill(pgid: int, sig: int) -> None:
    """The SIGKILL the operating system refuses, and the SIGTERM it does not.

    The escalation is the case the contract is about: the group is asked to
    end, the leader takes the signal and ends, and the member that changed
    its credentials is still there - and the SIGKILL that would end it is
    refused. The answer the library gives is the group's, and not the
    leader's.
    """
    if sig == signal.SIGKILL:
        raise PermissionError(1, "operation not permitted")
    REAL_OS_KILLPG(pgid, sig)


def _swallow_the_kill(pgid: int, sig: int) -> None:
    """The SIGKILL that reaches nobody, and the SIGTERM that does.

    The operating system says the group was REACHED: the call succeeded,
    and it says nothing about the member the signal did not take. A group
    kill that succeeds is not a group that is empty, and the library has to
    ask about the group itself.
    """
    if sig == signal.SIGKILL:
        return
    REAL_OS_KILLPG(pgid, sig)


def test_the_end_of_the_leader_is_not_the_end_of_the_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The end of the leader is not the end of the group.

    The leader ended on its own, the descendant is still in the group, and
    the group cannot be signalled: the group may still hold members, so the
    handle comes back - and the run does not say that the cleanup finished.
    """
    pidfile = tmp_path / "descendant.pid"
    monkeypatch.setattr(os, "killpg", _refuse_the_group)
    result = run(python(LEAVES_AND_EXITS, str(pidfile)), group_policy(timeout=5.0))
    descendant = int(pidfile.read_text())
    # The handle stands for the GROUP: the leader it leads is already gone,
    # and the members that stayed in it are the caller's.
    assert result.left_running is not None
    assert result.left_running.stands_for_group
    assert alive(descendant), "a refused signal stopped the descendant"
    # The group is still there, and the library does not call that a stopped
    # group: the stop is refused again, and the answer is the truth.
    assert stop_left_running(result.left_running) is False
    assert alive(descendant)
    # The handle keeps the ability to try again: the caller stops the group
    # for real, and the descendant dies with it.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(descendant)
    # And the handle may be asked twice: the stop that already happened is
    # not undone by asking again, and the answer does not change.
    assert stop_left_running(result.left_running) is True


def test_a_leader_that_is_alive_is_not_a_group_that_outlived_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handle that stands for a running child says so.

    The leader is still there - the group could not be signalled, and the
    leader took no signal either - so the handle is the CHILD, and the group
    it leads is stopped with it.

    Both signals are refused here: the group kill AND the signal that goes
    to the child itself as a last resort. A child that took the last
    resort is gone, and a group that holds nothing that runs is a group
    that is stopped - so a leader that is really still there is what makes
    the handle stand for the child.
    """
    monkeypatch.setattr(os, "killpg", _refuse_the_group)
    monkeypatch.setattr(os, "kill", _refuse_the_child)
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is not None
    assert not result.left_running.stands_for_group
    assert alive(result.left_running.pid)
    # The group is still there, so the stop is not a stopped group.
    assert stop_left_running(result.left_running) is False
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(result.left_running.pid)


def test_the_leader_that_died_on_the_signal_is_not_a_stopped_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The leader that took the signal is not the group that was stopped.

    The group is asked to end and the leader takes the signal and dies. The
    descendant that ignored it is still there, and the SIGKILL that would
    end it is refused - so the group could not be stopped, and the run must
    not say that it stopped anything. The handle comes back, and it keeps
    the ability to try again.
    """
    pidfile = tmp_path / "descendant.pid"
    monkeypatch.setattr(os, "killpg", _refuse_the_kill)
    result = run(
        python(LEADER_DIES_AND_DESCENDANT_SURVIVES, str(pidfile)),
        group_policy(timeout=0.5),
    )
    descendant = int(pidfile.read_text())
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is not None
    # The handle stands for the GROUP: the leader is gone, and the member
    # that stayed in the group is the caller's.
    assert result.left_running.stands_for_group
    assert result.stopped is False, "a group that could not be stopped was stopped"
    assert alive(descendant), "a refused signal stopped the descendant"
    # The group is still there, so the stop is not a stopped group.
    assert stop_left_running(result.left_running) is False
    assert alive(descendant)
    # And the handle keeps the ability to try again: the caller stops the
    # group for real, and the descendant dies with it.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(descendant)


def test_a_lost_ownership_is_not_a_group_that_was_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ECHILD` is not a proof that the group was stopped.

    A reaper of the caller's own takes the status of the library's child.
    The leader is then not ours any more: its number may be somebody else's
    by now, and the group it led may be another group's. So the library does
    not reach for the group - that could stop a stranger - and it does not
    say that the group was stopped either: the handle comes back, and the
    answer to a second stop is the truth.

    `ECHILD` is ALSO not a proof that the child is still running: it says
    the child is gone and the ownership is lost, and the two are different
    facts. The library keeps them apart - and neither of them is a group
    that was stopped.

     This is the shape a host with `SA_NOCLDWAIT` has: the kernel reaps
     the child, nobody may wait for it, and the library cannot see the flag
     - so it cannot refuse the host, and it has to refuse to guess instead.
    """
    real_waitid = os.waitid
    real_waitpid = os.waitpid
    stolen = False

    def _waitid(idtype: int, pid: int, options: int) -> Any:
        nonlocal stolen
        info = real_waitid(idtype, pid, options)
        if info is not None and not stolen:
            # Somebody else takes the status the moment the leader is gone.
            stolen = True
            real_waitpid(pid, 0)
        return info

    monkeypatch.setattr(os, "waitid", _waitid)
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert stolen, "the status was not taken by anybody"
    # The run does not claim that the cleanup finished: the handle is the
    # caller's, and the ownership of the group is lost with the leader.
    assert result.left_running is not None
    assert result.stopped is False
    # And the group is not reached for: the number may be somebody else's.
    assert stop_left_running(result.left_running) is False


def test_a_group_kill_that_reached_nobody_is_not_a_stopped_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A signal that was DELIVERED is not a group that is EMPTY.

    The group kill succeeds - the operating system says the group was
    reached - and the member that the signal did not take is still there:
    a member that changed its credentials refuses the signal of the user
    that started it, and the kill says nothing about it. So the library
    asks about the GROUP itself, and a group that still holds a member
    that runs comes back with the handle - and the run does not say that
    the cleanup finished.
    """
    pidfile = tmp_path / "descendant.pid"
    monkeypatch.setattr(os, "killpg", _swallow_the_kill)
    result = run(
        python(LEADER_DIES_AND_DESCENDANT_SURVIVES, str(pidfile)),
        group_policy(timeout=0.5),
    )
    descendant = int(pidfile.read_text())
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is not None
    # The handle stands for the GROUP: the leader is gone, and the member
    # that stayed in it is the caller's.
    assert result.left_running.stands_for_group
    assert result.stopped is False, "a group that still holds a member was stopped"
    assert alive(descendant), "a signal that reached nobody stopped the descendant"
    # The group is still there, so the stop is not a stopped group.
    assert stop_left_running(result.left_running) is False
    assert alive(descendant)
    # And the handle keeps the ability to try again: the caller stops the
    # group for real, and the descendant dies with it.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(descendant)


def test_a_group_that_outlived_a_finished_run_is_not_a_stopped_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run that FINISHED on its own asks about the group as well.

    The child ended by itself, and the descendant that outlived it holds
    the pipe - so the capture never finished and the group was settled.
    The group kill was delivered to the leader, which was already gone,
    and the member that refused the signal is still there. The handle is
    the group's, and the caller can still stop it.
    """
    monkeypatch.setattr(os, "killpg", _swallow_the_kill)
    result = run(python(OUTLIVED_BY_ITS_GROUP), group_policy(timeout=5.0))
    descendant = int(result.stdout)
    assert result.left_running is not None
    assert result.left_running.stands_for_group
    assert alive(descendant), "a signal that reached nobody stopped the descendant"
    # The group is still there, so the stop is not a stopped group.
    assert stop_left_running(result.left_running) is False
    assert alive(descendant)
    # And the handle keeps the ability to try again: the caller stops the
    # group for real, and the descendant dies with it.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(descendant)


def test_a_group_that_only_looked_empty_once_is_not_an_empty_group(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A snapshot can miss a member, so the group is asked about TWICE.

    The members of the group are read out of `/proc`, and the read is a
    SNAPSHOT: a member that forks while the snapshot is taken leaves a
    child the snapshot cannot see - a new pid lands in the middle of the
    range, and the walk has already passed it. So the FIRST look is made
    to answer the way such a snapshot answers - "nothing runs" - and the
    runner has to ask AGAIN: the second look finds the member that is
    still there, so the group is not empty, and it comes back with the
    handle instead of being reported as stopped.

    The member is not stopped here either: the group kill is swallowed by
    the test, so what is being checked is the QUESTION, not the kill.
    """
    pidfile = tmp_path / "descendant.pid"
    monkeypatch.setattr(os, "killpg", _swallow_the_kill)
    real = process_kit.backend.group_state
    looks: list[subprocess.Popen[Any]] = []

    def the_first_look_misses_the_member(
        proc: subprocess.Popen[Any], deadline: float | None = None
    ) -> backend.GroupState:
        looks.append(proc)
        if len(looks) == 1:
            # The answer of a snapshot that missed the member.
            return backend.GroupState.EMPTY
        return real(proc, deadline)

    monkeypatch.setattr(process_kit.backend, "group_state", the_first_look_misses_the_member)
    result = run(
        python(LEADER_DIES_AND_DESCENDANT_SURVIVES, str(pidfile)),
        group_policy(timeout=0.5),
    )
    descendant = int(pidfile.read_text())
    assert isinstance(result.outcome, TimedOut)
    assert len(looks) >= 2, "the group was asked about once, and once is not enough"
    assert result.left_running is not None
    assert result.left_running.stands_for_group
    assert result.stopped is False, "a group that still holds a member was stopped"
    assert alive(descendant), "a member the first look missed was lost"
    # The handle keeps the ability to try again: the caller stops the group
    # for real, and the descendant dies with it.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(descendant)


def test_the_group_is_hard_stopped_between_the_two_looks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hard stop BETWEEN the looks is what makes the second look worth taking.

    A look at the members of the group is a SNAPSHOT: a member that forks
    while the look is taken leaves a child the look cannot see - a new pid
    lands in the middle of the range, and the walk has already passed it.
    Two looks in a row are not a proof either: the member that forks while
    the SECOND look is taken leaves a child that look cannot see as well.

    So the group is hard stopped between the two looks, and that stop is
    what catches the child the look could not see: it is killed before the
    next look has to find it. The order of the two is the contract, and
    it is checked here as it happens.
    """
    events: list[str] = []
    real_group_state = process_kit.backend.group_state
    real_killpg = os.killpg

    def _group_state(
        proc: subprocess.Popen[Any], deadline: float | None = None
    ) -> backend.GroupState:
        events.append("look")
        return real_group_state(proc, deadline)

    def _killpg(pgid: int, sig: int) -> None:
        events.append(f"signal {sig}")
        real_killpg(pgid, sig)

    monkeypatch.setattr(process_kit.backend, "group_state", _group_state)
    monkeypatch.setattr(os, "killpg", _killpg)
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    looks = [index for index, event in enumerate(events) if event == "look"]
    assert len(looks) >= 2, f"the group was asked about once: {events}"
    between = events[looks[0] + 1 : looks[1]]
    assert f"signal {signal.SIGKILL}" in between, (
        f"the group was not stopped between the two looks: {events}"
    )


def test_the_hard_stop_between_the_looks_catches_the_member_the_first_look_missed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The hard stop between the looks CATCHES the member the look missed.

    The order of the two looks and the stop between them is one half of
    the promise, and the test before this one pins the ORDER. The other
    half is the EFFECT: a member that a look could not see is killed by
    the stop that goes out between the looks, and not merely looked for
    again. A test that only recorded the order would pass with an
    implementation that asked about the group twice and never stopped it,
    and the member would keep working - so this one checks that the
    member is GONE.

    THE MEMBER IS ALIVE AT THE FIRST LOOK, and it is not there by the
    second one: it is a descendant that ignores SIGTERM, so the group
    kill of the first stop cannot reach it - that escalation is swallowed
    here, because a member that refuses the final signal is exactly the
    case the two looks exist for - and the first look is made to answer
    the way a snapshot that missed the member answers.

    So the member is there, the first look cannot see it, and the stop
    between the looks is the REAL one: the member is killed by it, and
    the second look finds nothing running.
    """
    pidfile = tmp_path / "descendant.pid"
    events: list[str] = []
    real_killpg = os.killpg
    real_group_state = process_kit.backend.group_state
    kills: list[int] = []

    def _killpg(pgid: int, sig: int) -> None:
        if sig == signal.SIGKILL:
            kills.append(sig)
            if len(kills) == 1:
                # The escalation of the FIRST stop is swallowed: the member
                # that refuses it is the one the two looks are for, and it
                # has to be alive at the first look.
                events.append("signal 9 (refused)")
                return
        events.append(f"signal {sig}")
        real_killpg(pgid, sig)

    looks: list[subprocess.Popen[Any]] = []

    def _group_state(
        proc: subprocess.Popen[Any], deadline: float | None = None
    ) -> backend.GroupState:
        looks.append(proc)
        if len(looks) == 1:
            # The answer of a snapshot that missed the member.
            events.append("look")
            return backend.GroupState.EMPTY
        events.append("look")
        return real_group_state(proc, deadline)

    monkeypatch.setattr(os, "killpg", _killpg)
    monkeypatch.setattr(process_kit.backend, "group_state", _group_state)
    result = run(
        python(LEADER_DIES_AND_DESCENDANT_SURVIVES, str(pidfile)),
        group_policy(timeout=0.5),
    )
    descendant = int(pidfile.read_text())
    assert isinstance(result.outcome, TimedOut)
    assert len(looks) >= 2, f"the group was asked about once: {events}"
    # The stop BETWEEN the looks was the real one, and not the escalation
    # of the first stop that was refused.
    between = events[events.index("look") + 1 : events.index("look", events.index("look") + 1)]
    assert f"signal {signal.SIGKILL}" in between, (
        f"the group was not stopped between the two looks: {events}"
    )
    # And the member the first look missed is GONE: the stop between the
    # looks is what caught it, and the second look finds nothing running.
    # It is asked whether the member still WORKS: a member that was
    # killed and whose parent is gone waits to be reaped by the init of
    # the host, and how promptly that happens is not this test's business.
    assert wait_not_running(descendant), "the member the first look missed is still running"
    assert result.left_running is None, "a group that was settled came back with a handle"


def test_a_handle_that_the_second_stop_made_stale_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The handle from the FIRST attempt may be STALE.

    The first attempt to stop the group did not reach it, so the handle
    came back with the run - and the second attempt reached it, and the
    group is stopped. The handle is then about a group that is already
    stopped: it is dropped, the leader is reaped, and no zombie is left
    behind for the caller to clean up.

    The first attempt is made to fail here, and the second one is left
    alone: what is being checked is that the cleanup believes the facts it
    has, and not that a signal failed once.

    And the DESCENDANT is checked too: the handle is dropped because the
    group is stopped, and a group that is stopped is a group whose members
    are gone. A test that only looked at the leader would pass even when
    the descendant was left running - which is the one thing the handle
    was dropped for.
    """
    pidfile = tmp_path / "child.pid"
    real = process_kit.backend.stop_group
    graces: list[float] = []

    def the_first_attempt_does_not_reach_the_group(
        proc: subprocess.Popen[Any], grace: float
    ) -> bool:
        graces.append(grace)
        if len(graces) == 1:
            return False
        return real(proc, grace)

    monkeypatch.setattr(
        process_kit.backend, "stop_group", the_first_attempt_does_not_reach_the_group
    )
    result = run(python(CHILD_AND_HOLDER_PIDS, str(pidfile)), group_policy(timeout=0.5))
    child, descendant = (int(part) for part in pidfile.read_text().split())
    assert isinstance(result.outcome, TimedOut)
    assert len(graces) >= 2, "the group was stopped once, and once is not enough"
    assert result.left_running is None, "a handle for a stopped group was handed back"
    assert not _in_the_table(child), "the leader stayed behind as a zombie"
    assert wait_gone(descendant), "the descendant outlived the group that was stopped"


def _in_the_table(pid: int) -> bool:
    """Is the pid still in the process table - a zombie is still in it."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            handle.read(1)
    except OSError:
        return False
    return True


def test_an_exception_in_the_supervisor_leaves_no_child_behind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A child started by a run that blew up is stopped before the error escapes."""
    child_pid = tmp_path / "child.pid"
    descendant_pid = tmp_path / "descendant.pid"

    def boom(*args: object, **kwargs: object) -> tuple[str, int | None]:
        # Long enough for the child to record what it started.
        time.sleep(0.5)
        raise RuntimeError("the supervisor failed")

    monkeypatch.setattr(process_kit.runner, "_wait", boom)
    code = (
        "import os, subprocess, sys, time; "
        "open(sys.argv[1], 'w').write(str(os.getpid())); "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "open(sys.argv[2], 'w').write(str(p.pid)); "
        "time.sleep(30)"
    )
    with pytest.raises(RuntimeError):
        run(python(code, str(child_pid), str(descendant_pid)), group_policy(timeout=5.0))
    assert wait_gone(int(child_pid.read_text())), "the child outlived the run that started it"
    assert wait_gone(int(descendant_pid.read_text())), "the descendant outlived its group"


def test_a_read_error_stops_the_child_instead_of_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe that failed cannot be read, and the writer of it must not block for ever."""

    def broken(fd: int) -> bytes:
        raise OSError(5, "input/output error")

    monkeypatch.setattr(process_kit.capture, "read_chunk", broken)
    code = "import sys; sys.stdout.buffer.write(b'x' * 500000); sys.stdout.buffer.flush()"
    began = time.monotonic()
    result = run(python(code), group_policy(timeout=None))
    assert time.monotonic() - began < 10
    assert isinstance(result.outcome, CaptureFailed)
    assert result.returncode is None
    assert result.stopped is True
    assert result.partial is True
    assert result.truncated is False


def test_a_read_error_does_not_wait_for_a_child_that_keeps_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One pipe failed while the other was still going: the run still ends."""
    failed = []

    def broken(fd: int) -> bytes:
        if not failed:
            failed.append(fd)
            raise OSError(5, "input/output error")
        return os.read(fd, 65536)

    monkeypatch.setattr(process_kit.capture, "read_chunk", broken)
    code = (
        "import sys; "
        "sys.stdout.buffer.write(b'o' * 100000); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'e' * 100000); sys.stderr.buffer.flush(); "
        "import time; time.sleep(30)"
    )
    began = time.monotonic()
    result = run(python(code), group_policy(timeout=None))
    assert time.monotonic() - began < 10
    assert isinstance(result.outcome, CaptureFailed)


def test_a_cancelled_child_that_is_writing_to_both_streams_stops() -> None:
    """The cancel flag is looked at while the child is busy writing."""
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    code = (
        "import sys, time; "
        "sys.stdout.buffer.write(b'o' * 100000); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'e' * 100000); sys.stderr.buffer.flush(); "
        "time.sleep(30)"
    )
    result = run(python(code), group_policy(), cancelled=flag)
    assert isinstance(result.outcome, Cancelled)
    assert result.stopped is True


def test_a_deadline_during_a_large_stdin_transfer_ends_the_run() -> None:
    """The child never reads the payload, and the deadline still ends the run."""
    began = time.monotonic()
    result = run(
        python("import time; time.sleep(30)"), group_policy(timeout=0.5), stdin=b"x" * 2_000_000
    )
    assert isinstance(result.outcome, TimedOut)
    assert time.monotonic() - began < 10


def test_a_payload_the_child_never_reads_does_not_break_the_cleanup() -> None:
    """The drain reads PIPES, and the writer of the payload is not one.

    The payload is bigger than the pipe, and the child never reads it: the
    writer is still in the selector when the deadline ends the run, and the
    cleanup that follows reads the pipes. A writer has a `write` and no
    `read`, so a cleanup that took the writer for a pipe would end in an
    AttributeError instead of the answer - and the answer is what the
    caller is waiting for.

    So the run ends the way it ended before, nothing of it is left behind,
    and not one descriptor of it is left open.
    """
    before = open_descriptors()
    result = run(
        python("import time; time.sleep(30)"),
        group_policy(timeout=0.5),
        stdin=b"x" * (4 * 1024 * 1024),
    )
    assert isinstance(result.outcome, TimedOut)
    assert result.left_running is None, "the run left the child behind"
    assert open_descriptors() == before, "the run left a descriptor open"


def test_a_cancelled_payload_transfer_ends_as_a_cancellation() -> None:
    """The same run, cancelled instead of timed out: the same answer.

    The cancel flag and the deadline are two ways of ending a run, and the
    cleanup after them is the same one. So the writer of a payload that was
    never read is out of the way before the cleanup reads the pipes - and
    the answer is a cancellation, and not an exception.
    """
    flag = threading.Event()
    threading.Timer(0.3, flag.set).start()
    before = open_descriptors()
    result = run(
        python("import time; time.sleep(30)"),
        group_policy(),
        cancelled=flag,
        stdin=b"x" * (4 * 1024 * 1024),
    )
    assert isinstance(result.outcome, Cancelled)
    assert result.left_running is None, "the run left the child behind"
    assert open_descriptors() == before, "the run left a descriptor open"


def test_a_run_after_a_broken_one_still_answers() -> None:
    """A run that ended badly leaves nothing behind that a later run trips over."""
    broken = run(python("import sys; sys.exit(3)"), group_policy())
    assert broken.returncode == 3
    for _ in range(3):
        result = run(python(BOTH), group_policy())
        assert result.outcome == Exited()
        assert result.stdout == b"out"


def test_a_missing_working_directory_is_not_a_missing_command(tmp_path: Path) -> None:
    """ENOENT for a directory is not ENOENT for a command."""
    result = run(python("pass", cwd=tmp_path / "there-is-no-such-directory"), group_policy())
    assert isinstance(result.outcome, SpawnFailed)
    assert result.outcome.kind is SpawnFailureKind.OTHER


class _ScriptedClock:
    """A clock that answers with the values it was given.

    The runner asks the clock three questions per loop: when the budget
    starts, how long the loop may wait, and whether the budget is gone.
    The script decides the order, so the race is the test's and not the
    scheduler's.
    """

    def __init__(self, values: list[float]) -> None:
        self._values = list(values)

    def __call__(self) -> float:
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0]


def _expired_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clock whose budget is gone by the time the loop asks.

    The budget starts now, the loop waits its poll interval - so a child
    that finishes inside it is a zombie by the time the runner looks -
    and then the clock says the budget was spent a hundred seconds ago.
    """
    base = time.monotonic()
    monkeypatch.setattr(process_kit.lifecycle, "now", _ScriptedClock([base, base, base + 100.0]))


def test_the_deadline_beats_an_exit_the_runner_noticed_too_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget wins the race with an exit that was noticed after it.

    The child is gone before the runner looks, and the clock says the
    budget was spent before that. The runner cannot know when the child
    actually finished, so the budget is what it reports: a run that used
    up its budget is not a run that finished inside it.
    """
    _expired_clock(monkeypatch)
    result = run(
        CommandSpec("/bin/true"),
        group_policy(timeout=30.0, streams=StreamMode.INHERITED),
    )
    assert isinstance(result.outcome, TimedOut)
    assert result.returncode is None
    assert result.stopped is True


def test_an_exit_inside_the_budget_is_the_exit_the_runner_saw() -> None:
    """The same child, with a budget that is still there: the exit is the answer."""
    result = run(
        CommandSpec("/bin/true"),
        group_policy(timeout=30.0, streams=StreamMode.INHERITED),
    )
    assert isinstance(result.outcome, Exited)
    assert result.returncode == 0
    assert result.stopped is False


def test_the_cancel_flag_wins_over_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both arrive together, and the flag is the answer.

    The flag names THIS run; the deadline is a general budget. So the
    flag is what the runner obeys when the two come at once.
    """
    _expired_clock(monkeypatch)
    flag = threading.Event()
    flag.set()
    result = run(
        python("import time; time.sleep(30)"),
        group_policy(timeout=30.0),
        cancelled=flag,
    )
    assert isinstance(result.outcome, Cancelled)
    assert result.returncode is None
    assert result.stopped is True


def test_a_child_that_keeps_writing_does_not_outlive_the_deadline() -> None:
    """The deadline is looked at while both pipes are busy."""
    code = (
        "import os, sys, time\n"
        "while True:\n"
        "    os.write(1, b'o')\n"
        "    os.write(2, b'e')\n"
        "    time.sleep(0.01)\n"
    )
    began = time.monotonic()
    result = run(python(code), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    assert time.monotonic() - began < 10


def test_a_cancel_flag_that_is_already_set_stops_the_run() -> None:
    """The flag does not have to be set while the run is going."""
    flag = threading.Event()
    flag.set()
    result = run(
        python("import time; time.sleep(30)"),
        group_policy(timeout=30.0),
        cancelled=flag,
    )
    assert isinstance(result.outcome, Cancelled)
    assert result.returncode is None


def test_a_zero_cap_is_a_cap() -> None:
    """A cap of nothing is still a cap."""
    result = run(python("import sys; sys.stdout.write('x')"), group_policy(stdout_cap=0))
    assert isinstance(result.outcome, Capped)
    assert result.stdout_bytes == 0


def test_a_cap_that_lands_on_the_chunk_boundary_is_not_a_cap() -> None:
    """Exactly the cap is not over the cap."""
    chunk = process_kit.capture.CHUNK
    result = run(
        python(f"import sys; sys.stdout.buffer.write(b'x' * {chunk})"),
        group_policy(stdout_cap=chunk),
    )
    assert isinstance(result.outcome, Exited)
    assert result.stdout_bytes == chunk


def test_a_stderr_that_fails_when_the_stdout_is_done_is_a_failed_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One pipe reached EOF and the other failed, and the failure is reported.

    The child exits at once and a descendant of its own holds the pipes a
    little longer, so the stderr read fails instead of answering - and it
    fails a while AFTER the child is gone, so the run has the exit status
    of a child that ended on its own to report. The capture is a prefix,
    and it is a FAILED one: no limit was reached, so no limit is what
    shortened it.
    """
    fds: list[int] = []
    real_pipe = process_kit.capture.Pipe

    class RecordingPipe(real_pipe):  # type: ignore[misc, valid-type]
        def __init__(self, stream: object, cap: int | None) -> None:
            super().__init__(stream, cap)
            fds.append(self.fd)

    real_read = process_kit.capture.read_chunk

    def broken(fd: int) -> bytes | None:
        if len(fds) > 1 and fd == fds[1]:
            raise OSError(5, "input/output error")
        return real_read(fd)

    monkeypatch.setattr(process_kit.capture, "Pipe", RecordingPipe)
    monkeypatch.setattr(process_kit.capture, "read_chunk", broken)
    result = run(python(FAILS_AFTER_THE_CHILD), group_policy())
    assert isinstance(result.outcome, CaptureFailed)
    assert result.returncode == 0
    assert result.truncated is False


def test_a_descendant_that_leaves_the_group_keeps_running(tmp_path: Path) -> None:
    """A group kill is not a containment mechanism, and the suite says so.

    The descendant calls `setsid()`, so it leads a group of its own by the
    time the deadline arrives, and the owned group cannot reach it. That
    is the documented limit and not a defect: a stronger guarantee is a
    different mechanism.
    """
    pidfile = tmp_path / "pid"
    code = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', "
        "'import os, time; os.setsid(); time.sleep(30)']); "
        "open(sys.argv[1], 'w').write(str(p.pid)); "
        "time.sleep(30)"
    )
    result = run(python(code, str(pidfile)), group_policy(timeout=1.0))
    assert isinstance(result.outcome, TimedOut)
    pid = int(pidfile.read_text())
    try:
        assert alive(pid), "the descendant that left the group was stopped anyway"
    finally:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(pid, signal.SIGKILL)


def test_a_relative_executable_is_found_in_the_working_directory(tmp_path: Path) -> None:
    """The command is looked up where the working directory says."""
    script = tmp_path / "hello"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    result = run(CommandSpec("./hello", cwd=tmp_path), group_policy())
    assert result.stdout == b"hi\n"


def test_an_empty_path_finds_no_command() -> None:
    """An empty PATH is the current directory, and the command is not there."""
    result = run(CommandSpec("true", env={"PATH": ""}), group_policy())
    assert isinstance(result.outcome, SpawnFailed)
    assert result.outcome.kind is SpawnFailureKind.MISSING_EXECUTABLE


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="no /proc on this system")
def test_a_failed_spawn_leaves_no_descriptor_behind() -> None:
    """A command that never started opens nothing and leaves nothing."""
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(5):
        result = run(CommandSpec("there-is-no-such-command"), group_policy())
        assert isinstance(result.outcome, SpawnFailed)
    assert len(os.listdir("/proc/self/fd")) == before


def test_an_exception_while_the_selector_is_made_leaves_no_child_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken selector stops the child, and the error still reaches the caller."""
    started: list[int] = []
    real_popen = subprocess.Popen

    def recording(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = real_popen(*args, **kwargs)
        started.append(proc.pid)
        return proc

    def broken() -> selectors.BaseSelector:
        raise OSError("no selector here")

    monkeypatch.setattr(process_kit.runner.subprocess, "Popen", recording)
    monkeypatch.setattr(process_kit.runner.selectors, "DefaultSelector", broken)
    with pytest.raises(OSError):
        run(python("import time; time.sleep(30)"), group_policy(timeout=30.0))
    assert started, "the child was never started"
    assert wait_gone(started[0]), "the child outlived the run that started it"


class _RecordingFlag:
    """A cancel flag that says when it was asked."""

    def __init__(self, events: list[str]) -> None:
        self._events = events

    def is_set(self) -> bool:
        self._events.append("flag")
        return True


def _record_the_loop(monkeypatch: pytest.MonkeyPatch, events: list[str]) -> None:
    """Record the ORDER of the loop's questions and of the signals.

    The order is the contract, and an outcome cannot prove it: the old
    runner asked the child first and got the same answers. So the questions
    and the signals are recorded as they happen.
    """
    real_poll = subprocess.Popen.poll
    real_killpg = os.killpg
    real_stop = process_kit.lifecycle.stop

    def _poll(self: subprocess.Popen[Any]) -> int | None:
        events.append("poll")
        return real_poll(self)

    def _killpg(pgid: int, sig: int) -> None:
        events.append("killpg")
        real_killpg(pgid, sig)

    def _stop(proc: subprocess.Popen[Any], strategy: object, deadline: float) -> bool:
        events.append("stop")
        return real_stop(proc, strategy, deadline)

    monkeypatch.setattr(subprocess.Popen, "poll", _poll)
    monkeypatch.setattr(os, "killpg", _killpg)
    monkeypatch.setattr(process_kit.lifecycle, "stop", _stop)


def test_the_cancel_flag_is_asked_before_the_child_is_polled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flag names THIS run, so it is asked while the child is still ours.

    `poll()` REAPS the child, and a reaped child's pid may be handed to
    another process - so a signal sent after a poll can land on somebody
    else's work, and a group kill can land on somebody else's group. The
    flag is asked first, so the child is still ours when the signal goes
    out.
    """
    events: list[str] = []
    _record_the_loop(monkeypatch, events)
    flag = _RecordingFlag(events)
    result = run(
        python("import time; time.sleep(30)"),
        group_policy(timeout=30.0),
        cancelled=flag,
    )
    assert isinstance(result.outcome, Cancelled)
    assert events[0] == "flag", f"the child was polled before the flag was asked: {events}"
    assert "killpg" in events
    first_poll = events.index("poll") if "poll" in events else len(events)
    assert events.index("killpg") < first_poll


def test_the_deadline_is_looked_at_before_the_child_is_polled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget is asked while the child is still ours, too.

    The same race as the flag, with the same answer: the child is not
    polled - and so not reaped - before the budget is looked at.
    """
    events: list[str] = []
    _record_the_loop(monkeypatch, events)
    _expired_clock(monkeypatch)
    result = run(
        CommandSpec("/bin/true"),
        group_policy(timeout=30.0, streams=StreamMode.INHERITED),
    )
    assert isinstance(result.outcome, TimedOut)
    assert events[0] == "stop", f"the child was polled before the budget was looked at: {events}"
    first_poll = events.index("poll") if "poll" in events else len(events)
    assert events.index("killpg") < first_poll


def test_a_finished_run_still_settles_the_group_it_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that ended on its own does not leave the group it owns behind.

    The group is identified by the leader's number, and the leader is not
    reaped before the cleanup is done - so the number is still ours when
    the group is settled, and every signal goes out right after the
    ownership was proved. A group that outlives the run is a group nobody
    owns, and that is the one thing the library must not leave behind.
    """
    events = _record_the_backend(monkeypatch)
    result = run(
        CommandSpec("/bin/true"),
        group_policy(timeout=30.0, streams=StreamMode.INHERITED),
    )
    assert isinstance(result.outcome, Exited)
    assert result.returncode == 0
    signals = [sig for name, sig in events if name == "signal"]
    assert signals, "the group the run owns was not settled"
    for index, event in enumerate(events):
        if event[0] == "signal":
            assert events[index - 1] == ("ours", True), "a signal went out without the ownership"


def test_a_child_that_died_on_its_own_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead child is not killed again - its number may be somebody else's now.

    The handle holds the CHILD, so the runner can tell that the child is
    gone and leave its number alone.
    """
    kills: list[int] = []
    real_os_kill = os.kill
    state = {"during": True}

    def _record(pid: int, sig: int) -> None:
        if sig == signal.SIGKILL:
            if state["during"]:
                # The signal is refused while the run is going on: the child
                # is the caller's then, and the refusal is not a kill.
                raise PermissionError(1, "operation not permitted")
            kills.append(pid)
        real_os_kill(pid, sig)

    monkeypatch.setattr(os, "kill", _record)
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=0.3, streams=StreamMode.CAPTURED)
    result = run(python("import time; time.sleep(0.8)"), policy)
    assert result.left_running is not None
    state["during"] = False
    time.sleep(1.0)  # the child finishes on its own
    assert stop_left_running(result.left_running) is True
    assert kills == [], "a child that died on its own was signalled anyway"


def test_a_signal_that_was_refused_is_not_a_stopped_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller is told the truth: the child is still running."""
    monkeypatch.setattr(os, "kill", _refuse)
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=0.3, streams=StreamMode.CAPTURED)
    result = run(python("import time; time.sleep(30)"), policy)
    assert result.left_running is not None
    assert stop_left_running(result.left_running) is False
    assert alive(result.left_running.pid)
    # And the child is still the caller's to end.
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert wait_gone(result.left_running.pid)


def test_the_direct_child_that_refused_the_signal_answers_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deadline ends the ANSWER, even when the signal was refused.

    The whole run is measured and not a private method: the child refuses
    the signal, so the runner asks it once and never waits for it, and the
    answer comes at the deadline and not a window later. A wait that was
    added after the deadline would push the answer past it, and the
    deadline is the contract of the direct-child strategy.

    THIS IS THE REFUSAL PATH THROUGH THE COMPLETE RUNNER: the signal the
    library really sends is refused by the operating system, and the whole
    run - the deadline, the stop, the hand back - is measured around it.
    The child holds the captured pipes open for the whole of its life, so a
    runner that waited for the pipe to close would be waiting for the
    child to end: the bound below would be broken by exactly the change it
    pins.

    THE MEASUREMENT IS THE FASTEST OF THREE RUNS. The noise of a machine -
    a process that is descheduled for a moment, a child that starts late -
    only ever ADDS time, so the fastest run is the one that was least
    disturbed, and a wait that the strategy does not have would be in
    EVERY run. A single run would be a measurement of the machine as much
    as of the library, and a second spawn to calibrate against would be
    another measurement of the machine - so there is none: the three runs
    are the same command under the same policy, and the fastest one is
    what the contract is read from.
    """
    monkeypatch.setattr(os, "kill", _refuse)
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=0.3, streams=StreamMode.CAPTURED)
    elapsed: list[float] = []
    children: list[LeftRunning] = []
    for _ in range(3):
        started = time.monotonic()
        result = run(python("import time; time.sleep(30)"), policy)
        elapsed.append(time.monotonic() - started)
        # The child refused the signal, so it is the caller's now.
        assert result.left_running is not None
        assert alive(result.left_running.pid)
        children.append(result.left_running)
    best = min(elapsed)
    # The answer came AT the deadline: the run did not wait for a child it
    # may not signal, and it did not wait a window longer either. The slack
    # is a tenth of a second - it covers the scheduling of the machine and
    # nothing else, so a window that was added after the deadline would be
    # a window the contract does not have.
    assert 0.25 <= best < 0.4, f"the run answered {best:.3f}s after the deadline"
    monkeypatch.undo()
    for child in children:
        assert stop_left_running(child) is True
        assert wait_gone(child.pid)


def test_stopping_a_hand_back_child_twice_is_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handle may be used twice: the second call finds nothing to do."""
    monkeypatch.setattr(os, "kill", _refuse)
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=0.3, streams=StreamMode.CAPTURED)
    result = run(python("import time; time.sleep(30)"), policy)
    assert result.left_running is not None
    monkeypatch.undo()
    assert stop_left_running(result.left_running) is True
    assert stop_left_running(result.left_running) is True
    assert wait_gone(result.left_running.pid)


def _no_poll(self: object) -> int:
    """A poll that is never allowed: it reaps, and it must not be used."""
    raise AssertionError("the leader's completion was decided by a poll")


def test_an_interrupted_question_is_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal that interrupted the question is not an answer.

    The question is asked again, and the run ends as it would have: the
    child that finished is `Exited`. The poll is not allowed anywhere -
    it reaps, and a reaped leader is a leader whose number may be
    somebody else's.
    """
    real_waitid = os.waitid
    asked: list[int] = []

    def _waitid(*args: Any, **kwargs: Any) -> Any:
        asked.append(1)
        if len(asked) == 1:
            raise InterruptedError("a signal came in")
        return real_waitid(*args, **kwargs)

    monkeypatch.setattr(os, "waitid", _waitid)
    monkeypatch.setattr(subprocess.Popen, "poll", _no_poll)
    result = run(python("import sys; sys.stdout.write('ok')"), group_policy(timeout=10.0))
    assert isinstance(result.outcome, Exited)
    assert result.stdout == b"ok"
    assert len(asked) > 1, "the question was not asked again"


def test_the_questions_are_asked_again_without_growing_the_stack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry is a LOOP: the stack does not grow with the signals.

    A question that is interrupted is asked again - and again, and again.
    Asked again RECURSIVELY, every signal would add a frame, and a process
    that takes signals would kill the run with a `RecursionError` in the
    middle of the cleanup. The storm here is longer than Python's recursion
    limit, so a recursive retry cannot pass this test.
    """
    real_waitid = os.waitid
    storm = 1500
    left = storm

    def _waitid(*args: Any, **kwargs: Any) -> Any:
        nonlocal left
        if left > 0:
            left -= 1
            raise InterruptedError("a signal came in")
        left = storm
        return real_waitid(*args, **kwargs)

    monkeypatch.setattr(os, "waitid", _waitid)
    monkeypatch.setattr(subprocess.Popen, "poll", _no_poll)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert process_kit.backend.gone(child) is False
        assert process_kit.backend.ours(child) is True
    finally:
        os.kill(child.pid, signal.SIGKILL)
        child.wait()


def test_a_storm_of_signals_does_not_recurse_the_questions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A question that keeps being interrupted is asked AGAIN, not deeper.

    A process that takes signal after signal makes every question about it
    fail with `InterruptedError`. Asking again recursively would grow the
    Python stack once per signal, and the run would die of a
    `RecursionError` exactly where it is trying to clean up. The retry is a
    loop: any number of interruptions is answered, and the run still ends
    the way it would have ended.

    The storm is longer than Python's recursion limit, so a recursive retry
    cannot pass this test.
    """
    real_waitid = os.waitid
    storm = 1500
    left = storm
    interrupted = 0

    def _waitid(*args: Any, **kwargs: Any) -> Any:
        nonlocal left, interrupted
        if left > 0:
            left -= 1
            interrupted += 1
            raise InterruptedError("a signal came in")
        left = storm
        return real_waitid(*args, **kwargs)

    monkeypatch.setattr(os, "waitid", _waitid)
    monkeypatch.setattr(subprocess.Popen, "poll", _no_poll)
    result = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    assert interrupted >= storm, "the questions were not interrupted enough to matter"


def test_a_leader_that_cannot_be_asked_about_is_not_signalled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leader we cannot ask about is a leader we may not signal.

    The question failed, so the ownership of the group cannot be proven,
    and a group id that may belong to somebody else is left alone. The
    failure is not swallowed: the caller hears about it, and the child
    that is still running travels with the error.
    """
    signalled: list[int] = []

    def _broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("the question cannot be answered")

    def _killpg(pgid: int, sig: int) -> None:
        signalled.append(pgid)

    monkeypatch.setattr(os, "waitid", _broken)
    monkeypatch.setattr(os, "killpg", _killpg)
    with pytest.raises(OSError) as failure:
        run(python("import time; time.sleep(30)"), group_policy(timeout=1.0))
    assert signalled == [], "the group was signalled without a proven ownership"
    # The child is still running, and it is the caller's now.
    handle = left_running_of(failure.value)
    assert handle is not None, "the child was lost behind the error"
    assert alive(handle.pid)
    monkeypatch.undo()
    assert stop_left_running(handle) is True
    assert wait_gone(handle.pid)


def test_the_leader_is_never_polled_for_its_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leader's completion is never decided by a poll.

    A poll reaps, and a reaped leader's number may be handed to somebody
    else - so the group it leads may be handed to another group, and the
    cleanup would signal a stranger's processes. The leader is asked
    without reaping, and it is reaped at the end.
    """
    monkeypatch.setattr(subprocess.Popen, "poll", _no_poll)
    finished = run(python("import sys; sys.stdout.write('ok')"), group_policy(timeout=10.0))
    assert isinstance(finished.outcome, Exited)
    assert finished.stdout == b"ok"
    stopped = run(python("import time; time.sleep(30)"), group_policy(timeout=0.5))
    assert isinstance(stopped.outcome, TimedOut)


def test_the_capture_window_may_answer_after_the_deadline() -> None:
    """The deadline bounds the child; the capture has a window of its own.

    A child that ends on its own may leave a descendant holding the pipe,
    and the readers are given the drain grace to reach EOF. That window is
    a separate, bounded budget: the answer may come after the deadline -
    by that much, and by no more.

    The window of the CAPTURE is not the only one: the group that outlived
    the child is settled with the grace it was promised, and that is a
    window of its own. The answer may come after the deadline by the drain
    grace, the terminate grace and the tail - and by no more.
    """
    policy = ProcessPolicy(
        strategy=OwnedProcessGroup(drain_grace=1.0),
        timeout=0.5,
        streams=StreamMode.CAPTURED,
    )
    began = time.monotonic()
    result = run(python(HOLDER), policy)
    elapsed = time.monotonic() - began
    assert isinstance(result.outcome, IncompleteCapture)
    # The child ended on its own, and the capture never did.
    assert elapsed >= 0.5, "the capture window was not used"
    assert elapsed < 3.0, "the answer came later than the window allows"
    pid = int(result.stdout.strip())
    assert wait_gone(pid), "the descendant outlived the group it belonged to"


def _no_selector() -> selectors.BaseSelector:
    """A selector that cannot be made."""
    raise OSError("no selector here")


def test_the_descendant_that_stayed_in_the_group_dies_with_the_leader() -> None:
    """The leader is gone, and the group it led is still settled.

    The leader's exit leaves the capture incomplete - a descendant still
    holds the pipe - and the cleanup signals the group the leader led, so
    a descendant that stayed in it does not outlive the run.
    """
    result = run(python(HOLDER), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    pid = int(result.stdout.strip())
    assert wait_gone(pid), "the descendant outlived the group it belonged to"


def test_the_descendant_that_left_the_group_is_not_stopped() -> None:
    """A group kill is not a containment mechanism, and it is not a licence.

    The descendant called `setsid()`, so it leads a group of its own. The
    owned group cannot reach it - and the cleanup must not reach for a
    group that is not ours either. And it is not handed back to the
    caller either: it left the group on its own, so the library does not
    own it, and a handle that says the library owns it would be a lie.
    """
    result = run(python(LEAVES), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    assert result.left_running is None, "a descendant that left the group was handed back as ours"
    pid = int(result.stdout.strip())
    try:
        assert alive(pid), "the descendant that left the group was stopped anyway"
    finally:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(pid, signal.SIGKILL)


def test_the_report_says_that_a_descendant_that_leaves_the_group_is_not_stopped() -> None:
    """The guarantee is said out loud, and not only in the tests.

    A caller that reads the capabilities of the strategy has to be told
    that the group does not stop a descendant that walked out of it - the
    promise is the narrow one, and a report that hid it would be a claim
    the library does not make.
    """
    limits = " ".join(backend.capabilities(OwnedProcessGroup()).limits)
    assert "leaves the group" in limits
    assert "not a containment mechanism" in limits


def test_a_descendant_that_left_the_group_survives_the_stop_of_the_group() -> None:
    """The limit of the mechanism, EXERCISED and not only described.

    The child starts a descendant that calls `setsid()`: it leads a group
    of its own, and the owned group cannot reach it. The run stops the
    group - and the descendant is still there afterwards. That is the
    promise of a process group, and a test that does not exercise it does
    not pin it: a future change could claim a containment the mechanism
    does not have while every other test stayed green.
    """
    result = run(python(LEAVES_AND_WAITS), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    pid = int(result.stdout.strip())
    try:
        assert alive(pid), "the descendant that left the group was stopped anyway"
    finally:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(pid, signal.SIGKILL)


def test_the_owned_group_is_signalled_while_it_is_still_ours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group id is signalled only while the leader is still ours.

    A reaped leader's pid may be handed to another process, and the group
    id may be handed to another group - so the signal has to go out while
    the leader is still a child of ours. A zombie keeps its pid reserved,
    and that is what the runner relies on.
    """
    ours: list[bool] = []
    real_killpg = os.killpg

    def _killpg(pgid: int, sig: int) -> None:
        try:
            os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            ours.append(True)
        except ChildProcessError:
            ours.append(False)
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _killpg)
    result = run(python(HOLDER), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    # The group is asked to end and then killed, so it is signalled twice -
    # and every signal goes out while the leader is still ours.
    assert ours, "the group was never signalled"
    assert all(ours), "the group was signalled after its leader was reaped"


def test_the_owned_group_is_signalled_while_it_is_still_ours_after_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The group is settled before the leader is reaped - in every path.

    A run that was stopped signals the group twice: once for the child,
    and once for the descendants that are still holding the pipe. The
    leader may not be reaped between the two, because a reaped leader's
    number may be handed to somebody else - and the group it leads with it.
    """
    ours: list[bool] = []
    real_killpg = os.killpg

    def _killpg(pgid: int, sig: int) -> None:
        try:
            os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            ours.append(True)
        except ChildProcessError:
            ours.append(False)
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _killpg)
    result = run(python(LEAVES_AND_WAITS), group_policy(timeout=0.5))
    assert isinstance(result.outcome, TimedOut)
    # The group is settled twice: once for the child, and once for the
    # descendant that is still holding the pipe.
    assert len(ours) > 1, "the group was settled only once"
    assert all(ours), "the group was signalled after its leader was reaped"
    # The descendant left the group, so it is not ours to stop.
    pid = int(result.stdout.strip())
    with contextlib.suppress(ProcessLookupError, OSError):
        os.kill(pid, signal.SIGKILL)


def test_a_group_that_is_already_gone_does_not_break_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A group that is not there any more is not a failure of the run."""

    def _gone(pgid: int, sig: int) -> None:
        raise ProcessLookupError(3, "no such process group")

    monkeypatch.setattr(os, "killpg", _gone)
    result = run(python(HOLDER), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    pid = int(result.stdout.strip())
    with contextlib.suppress(ProcessLookupError, OSError):
        os.kill(pid, signal.SIGKILL)


def test_a_descendant_that_holds_one_pipe_leaves_the_other_alone() -> None:
    """One held pipe is enough to make the capture incomplete."""
    result = run(python(HOLDER_OF_ONE), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    # The pipe nobody held reached its end, and the other one did not.
    assert result.stderr == b""
    pid = int(result.stdout.strip())
    assert wait_gone(pid), "the descendant outlived the group it belonged to"


def test_a_descendant_that_holds_the_stderr_leaves_that_capture_incomplete() -> None:
    """The STDERR pipe alone is held, and the capture is incomplete.

    The other direction of the same case: the descendant holds stderr and
    not stdout, so stdout reaches its end and stderr does not. A reader
    that treated the end of ONE pipe as the end of the capture would call
    this a complete run, and it is not one.
    """
    result = run(python(HOLDER_OF_STDERR), group_policy())
    assert isinstance(result.outcome, IncompleteCapture)
    assert result.partial is True
    assert result.complete is False
    # The pipe nobody held reached its end, and the other one did not.
    assert result.stdout.strip().isdigit()
    assert result.stderr == b""
    pid = int(result.stdout.strip())
    assert wait_gone(pid), "the descendant outlived the group it belonged to"


def test_a_child_that_closes_its_stdin_early_does_not_break_the_run() -> None:
    """A broken pipe is the child's choice, and not a failure of the run."""
    result = run(
        python("import sys; sys.stdin.buffer.read(1); sys.stdout.write('ok')"),
        group_policy(timeout=5.0),
        stdin=b"x" * 2_000_000,
    )
    assert isinstance(result.outcome, Exited)
    assert result.stdout == b"ok"


def test_a_busy_child_and_a_big_payload_still_end_on_time() -> None:
    """The deadline holds while the payload is in flight and the pipes are busy."""
    code = (
        "import os, sys, time\n"
        "sys.stdin.buffer.read()\n"
        "while True:\n"
        "    os.write(1, b'o')\n"
        "    os.write(2, b'e')\n"
        "    time.sleep(0.01)\n"
    )
    began = time.monotonic()
    result = run(python(code), group_policy(timeout=0.5), stdin=b"x" * 4_000_000)
    elapsed = time.monotonic() - began
    assert isinstance(result.outcome, TimedOut)
    assert elapsed < 5, "the busy child and the payload kept the runner past its budget"


def test_an_exception_hands_the_child_over_with_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The child that refused the signal is not lost behind an exception."""
    monkeypatch.setattr(os, "kill", _refuse)
    monkeypatch.setattr(process_kit.runner.selectors, "DefaultSelector", _no_selector)
    policy = ProcessPolicy(strategy=DirectChildOnly(), timeout=30.0, streams=StreamMode.CAPTURED)
    with pytest.raises(OSError) as failure:
        run(python("import time; time.sleep(30)"), policy)
    handle = left_running_of(failure.value)
    assert handle is not None, "the child was lost behind the error"
    assert alive(handle.pid)
    # And the caller owns it from then on.
    monkeypatch.undo()
    assert stop_left_running(handle) is True
    assert wait_gone(handle.pid)


def test_a_cleanup_that_works_leaves_the_error_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The child is gone, so the error is exactly the one that broke the run."""
    monkeypatch.setattr(process_kit.runner.selectors, "DefaultSelector", _no_selector)
    with pytest.raises(OSError) as failure:
        run(python("import time; time.sleep(30)"), group_policy(timeout=30.0))
    assert left_running_of(failure.value) is None
    assert str(failure.value) == "no selector here"


def test_a_cleanup_that_fails_does_not_mask_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both causes are kept, and the original error is the one that travels."""
    monkeypatch.setattr(process_kit.runner.selectors, "DefaultSelector", _no_selector)

    def _broken_cleanup(proc: subprocess.Popen[Any], strategy: object, deadline: float) -> None:
        raise OSError("the cleanup failed too")

    monkeypatch.setattr(process_kit.lifecycle, "stop", _broken_cleanup)
    with pytest.raises(OSError) as failure:
        run(python("import time; time.sleep(30)"), group_policy(timeout=30.0))
    # The error that broke the run is the one that travels.
    assert str(failure.value) == "no selector here"
    # And the failure of the cleanup is beside it, not over it.
    cleanup_error = getattr(failure.value, "cleanup_error", None)
    assert isinstance(cleanup_error, OSError)
    assert str(cleanup_error) == "the cleanup failed too"
    # And the child is gone: the last attempt stopped the group the failed
    # cleanup left behind, so there is nothing left to hand back.
    assert left_running_of(failure.value) is None
    monkeypatch.undo()


def test_a_group_that_could_not_be_stopped_is_handed_back(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A group the library could not stop is the CALLER's, not nobody's.

    The leader is gone, the descendant is still in the group, and the stop
    of the group failed. A group that outlives the run is a group nobody
    owns any more, so the handle comes back with the error - and the leader
    is NOT reaped, because its number is what the group is identified by.
    """
    pidfile = tmp_path / "descendant.pid"

    def boom(*args: object, **kwargs: object) -> process_kit.runner._Reason:
        # Long enough for the child to start its descendant and to end.
        time.sleep(0.5)
        raise RuntimeError("the supervisor failed")

    def _refuse(proc: Any, grace: float) -> bool:
        raise OSError("the group could not be signalled")

    monkeypatch.setattr(process_kit.runner, "_wait", boom)
    monkeypatch.setattr(process_kit.lifecycle, "kill_group", _refuse)
    with pytest.raises(RuntimeError, match="the supervisor failed") as failure:
        run(python(LEAVES_AND_EXITS, str(pidfile)), group_policy(timeout=30.0))
    # The error that broke the run is the one that travels.
    assert str(failure.value) == "the supervisor failed"
    # And the group is the caller's now.
    handle = left_running_of(failure.value)
    assert handle is not None, "the group was lost behind the error"
    descendant = int(pidfile.read_text())
    monkeypatch.undo()
    # The caller stops the group through the handle, and the descendant
    # dies with it.
    assert stop_left_running(handle) is True
    assert wait_gone(descendant), "the descendant outlived the group"


def test_a_failed_capture_leaves_no_descendant_behind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failure in the middle of the cleanup stops the group all the same.

    The leader ends, the descendant holds the pipe, and the drain fails:
    the group is still the run's to stop, and the run stops it - the error
    travels, and nothing of the run is left running behind it.
    """
    pidfile = tmp_path / "descendant.pid"

    def _broken(*args: object, **kwargs: object) -> bool:
        raise RuntimeError("the drain failed")

    monkeypatch.setattr(process_kit.capture, "drain", _broken)
    with pytest.raises(RuntimeError, match="the drain failed"):
        run(python(LEAVES_AND_EXITS, str(pidfile)), group_policy(timeout=30.0))
    descendant = int(pidfile.read_text())
    assert wait_gone(descendant), "the descendant outlived the run that started it"


def test_a_process_that_ignores_sigchld_is_refused(tmp_path: Path) -> None:
    """A host that reaps the children for us cannot be supervised.

    The kernel would reap the leader the moment it ends, so the ownership
    of the group could not be proved and the group could not be stopped
    safely. The run is REFUSED - before the child is started - and the
    refusal says why.

    The child is NOT started, and the test says so with a marker file: a
    refusal that came after the child was started would leave a process
    behind on a host the library cannot supervise, and the refusal would
    be a promise instead of a fact.
    """
    marker = tmp_path / "the-child-ran"
    helper = tmp_path / "ignore_sigchld.py"
    helper.write_text(
        "import signal, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
        "from process_kit import (CommandSpec, OwnedProcessGroup, ProcessPolicy,\n"
        "    StreamMode, UnsupportedHost)\n"
        "from process_kit.runner import run\n"
        "try:\n"
        "    run(CommandSpec(sys.executable, ('-c',\n"
        '        \'import sys; open(sys.argv[1], "w").write("ran")\', sys.argv[1])),\n'
        "        ProcessPolicy(strategy=OwnedProcessGroup(drain_grace=0.5), timeout=30.0,\n"
        "            streams=StreamMode.CAPTURED))\n"
        "except UnsupportedHost as refusal:\n"
        "    print('REFUSED', refusal)\n"
        "else:\n"
        "    print('ACCEPTED')\n"
    )
    refused = subprocess.run(
        [sys.executable, str(helper), str(marker)], capture_output=True, text=True, timeout=60.0
    )
    assert refused.returncode == 0, f"the helper failed: {refused.stderr}"
    assert "REFUSED" in refused.stdout, f"the run was not refused: {refused.stdout}"
    assert "SIGCHLD" in refused.stdout, f"the refusal does not say why: {refused.stdout}"
    assert not marker.exists(), "the child was started on a host that cannot be supervised"


@pytest.mark.skipif(
    platform.machine() != "x86_64",
    reason="the layout of struct sigaction is the one of this platform only",
)
def test_a_host_that_reaps_the_children_for_us_is_not_pretended_away(
    tmp_path: Path,
) -> None:
    """`SA_NOCLDWAIT` is a PRECONDITION, and the library does not pretend
    it has refused a host it cannot recognise.

    `SA_NOCLDWAIT` is `SIG_IGN` set from C, and Python cannot see it: the
    run is NOT refused up front, and the child is started. The kernel then
    reaps the leader the moment it ends, and the library cannot ask about
    a child it no longer owns - so the OWNERSHIP of the group is lost.

    Two things are pinned here, and they are the two halves of the
    contract:

    - the group is NOT reached for: the number of the group may be another
      group's by now, and a signal that cannot be proven is a signal that
      may land on a stranger. The test watches `os.killpg` itself;
    - the run does not report a cleanup that finished: it says the status
      was taken by another reaper, and the handle of the group comes back
      with the error, because the group is the caller's now.
    """
    marker = tmp_path / "the-group-was-signalled"
    helper = tmp_path / "no_cldwait.py"
    helper.write_text(
        "import ctypes, os, sys\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'src')!r})\n"
        "\n"
        "\n"
        "class Sigaction(ctypes.Structure):\n"
        "    _fields_ = [('sa_handler', ctypes.c_void_p),\n"
        "                ('sa_mask', ctypes.c_ubyte * 128),\n"
        "                ('sa_flags', ctypes.c_int),\n"
        "                ('sa_restorer', ctypes.c_void_p)]\n"
        "\n"
        "SA_NOCLDWAIT = 0x01000000\n"
        "action = Sigaction()\n"
        "action.sa_handler = 1  # SIG_IGN\n"
        "action.sa_flags = SA_NOCLDWAIT\n"
        "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
        "libc.sigaction(ctypes.c_int(17), ctypes.byref(action), None)\n"
        "\n"
        "real_killpg = os.killpg\n"
        "\n"
        "\n"
        "def watched_killpg(pgid: int, sig: int) -> None:\n"
        f"    open({str(marker)!r}, 'a').write(f'{{pgid}} {{sig}}\\n')\n"
        "    real_killpg(pgid, sig)\n"
        "\n"
        "os.killpg = watched_killpg\n"
        "\n"
        "from process_kit import CommandSpec, OwnedProcessGroup, ProcessPolicy, StreamMode\n"
        "from process_kit.runner import left_running_of, run\n"
        "\n"
        "try:\n"
        "    run(CommandSpec(sys.executable, ('-c', 'import time; time.sleep(2)')),\n"
        "        ProcessPolicy(strategy=OwnedProcessGroup(drain_grace=0.5), timeout=10.0,\n"
        "            streams=StreamMode.CAPTURED))\n"
        "except BaseException as failure:\n"
        "    print('ERROR', type(failure).__name__, failure)\n"
        "    print('HANDLE', left_running_of(failure) is not None)\n"
        "else:\n"
        "    print('RESULT')\n"
    )
    refused = subprocess.run(
        [sys.executable, str(helper)], capture_output=True, text=True, timeout=60.0
    )
    assert refused.returncode == 0, f"the helper failed: {refused.stderr}"
    assert "ERROR" in refused.stdout, f"the run did not say what happened: {refused.stdout}"
    assert "ChildProcessError" in refused.stdout, (
        f"the run reported a status it did not get: {refused.stdout}"
    )
    assert "another reaper" in refused.stdout, (
        f"the error does not name the reason: {refused.stdout}"
    )
    assert "HANDLE True" in refused.stdout, (
        f"the handle of the group did not come back: {refused.stdout}"
    )
    assert not marker.exists(), "the group was signalled without a proof that it is ours"


def test_the_direct_child_strategy_asks_once_and_never_waits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The direct-child strategy may NOT wait: the child is ASKED.

    The deadline ends the waiting, and nothing after it may add a second:
    the child is asked once, and the answer is the answer at that moment.
    """
    asked: list[int] = []

    def _asked(proc: Any) -> bool:
        asked.append(proc.pid)
        return False

    monkeypatch.setattr(process_kit.backend, "gone", _asked)
    proc = subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"])
    try:
        assert process_kit.lifecycle.reap(proc, DirectChildOnly(), time.monotonic() + 1.0) is False
    finally:
        proc.kill()
        proc.wait(timeout=5.0)
    assert len(asked) == 1, "the child was asked more than once"


def test_a_child_that_another_reaper_took_is_gone_and_not_ours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A child that somebody else reaped is gone - and the ownership is lost.

    The two are DIFFERENT facts, and the answer keeps them apart: the child
    does not run any more - `ECHILD` means the kernel has no such child to
    wait for - so the handle holds nothing that runs. The ownership of the
    child's number is lost with it, and that is not a group that was
    stopped: the direct-child strategy owns no group, so there is nothing
    else that the lost ownership could have left behind.
    """
    proc = subprocess.Popen([PYTHON, "-c", "import time; time.sleep(30)"])
    handle = LeftRunning(_process=proc)
    real_waitpid = os.waitpid

    def _stolen(pid: int, options: int) -> tuple[int, int]:
        # Somebody else takes the status, and the library is told that
        # there is nothing left to wait for.
        real_waitpid(pid, 0)
        raise ChildProcessError(10, "No child processes")

    monkeypatch.setattr(os, "waitpid", _stolen)
    try:
        assert stop_left_running(handle) is True
    finally:
        monkeypatch.undo()
        assert wait_gone(proc.pid)
