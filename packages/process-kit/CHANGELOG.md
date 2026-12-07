# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## The version policy

- The version is IMMUTABLE. A released version is never changed, and a
  consumer pins a released version: `process-kit==0.1.0`.
- A release never depends on a moving branch. The tag is the source of the
  release, and the package is built from that tag.
- A CHANGE in the public API - a new outcome, a changed field, a changed
  rule - is a MINOR or a MAJOR release, and the changelog says which.
- A change that only fixes a bug, or only rewrites what the docs said, is a
  PATCH.

## [0.1.0] - 2026-12-07

The first release: the neutral API two consumers agreed on, and the contract
suite that proves it.

### Added

- `CommandSpec` - the identity of a command: argv, cwd, environment, passed
  descriptors. `env=None` (inherit) and `env={}` (intentionally empty) are
  different commands.
- `ProcessPolicy` with `OwnedProcessGroup` and `DirectChildOnly` - the two
  termination strategies, closed, and neither with a default. The deadline is
  a finite positive number of seconds or `None`; the caps are bytes applied
  while the pipe is read, or `None` for no cap.
- `run` - the one entry point: it creates the child and owns its lifecycle.
- `RawResult` and the closed outcome vocabulary: `Exited`, `TimedOut`,
  `Cancelled`, `Capped`, `CaptureFailed`, `IncompleteCapture` and
  `SpawnFailed`, with the spawn failure saying whether the executable was
  missing, refused, or the operating system refused some other way. A missing
  working directory is not a missing command, and the spawn failure says so.
- The child is owned from the moment it starts: every way out of the runner
  stops it the way the strategy promised, and an exception is passed on to the
  caller instead of being swallowed into a result.
- A pipe that failed under the reader stops the child and is `CaptureFailed` -
  it is not a cap, and it is not a hang either.
- The order of the answers in the wait loop: the cancel flag is asked first
  and wins over the deadline and over an exit noticed in the same breath,
  and the deadline wins over an exit the runner noticed after the budget
  was gone. A run that used up its budget is a timeout, and it carries no
  exit status.
- A child that REFUSED the signal is handed back instead of being lost:
  `RawResult.left_running` carries the CHILD ITSELF and whether the group it
  leads belongs to this invocation, and `stop_left_running` stops it - the
  group only when this invocation created it - and reaps it. A run whose
  child refused the signal stopped nothing, and `stopped` says so. The
  handle is the process and not a number that names it, so a child that
  died on its own is never signalled again, and `stop_left_running` says
  whether the child is really gone.
- The wait loop asks the cancel flag and the deadline BEFORE it polls the
  child: `poll()` reaps the child, and a reaped child's number may be handed
  to somebody else, so the signal goes out while the child is still ours.
- The leader is NOT reaped until the cleanup is done, and the ownership of
  the group is PROVED before the signal goes out: the leader has to be
  waitable as our child, and a leader we cannot ask about is left alone
  rather than reached for. There is no fallback to the poll, which reaps -
  the package supports Linux only.
- The deadline bounds the CHILD, and the CAPTURE has a window of its own: a
  child that ends on its own may leave a descendant holding the pipe, and
  the readers are given the strategy's drain grace to reach EOF. The answer
  may come after the deadline, by that much and by no more - the wording
  now says what the runner does.
- The leader is NOT reaped until the cleanup is done: the exit is noticed
  without reaping it (`waitid` with `WNOWAIT`), and the group is stopped
  while the leader - a zombie that keeps its pid - is still ours. A group
  kill sent after the reap could land on a stranger's group.
- An exception does not lose the child: the error that propagates is the one
  that broke the run, a child that refused the signal travels with it
  (`left_running_of`), and a failure of the cleanup is reported beside the
  original error instead of over it.
- The payload is written in chunks, and the runner comes back to the loop
  between them: the deadline and the cancel flag are limits on the RUN, and
  a run that used up its budget has to be able to end while the payload is
  still in flight.
- The package ships the MIT licence and the copyright holder of the
  repository it is developed in, unchanged, until its own repository and
  its own owner are confirmed.
- `CommandSpec` refuses an UNORDERED collection of arguments or descriptors:
  the order of the arguments is the command line, and a set has none.
- A question that a signal interrupted is asked AGAIN, in a LOOP and not in
  a recursion: a process that takes signal after signal must not turn the
  cleanup into a `RecursionError`. Every other failure of the question is
  still a failure to answer, and it is still passed on to the caller.
- The exit status is taken from the operating system with `waitpid`, and
  not with `Popen.wait()` or `Popen.poll()`: when the child has been reaped
  by somebody else, CPython turns the `ECHILD` into the status 0, so a
  command that failed could be reported as a command that succeeded. A run
  that cannot know the status raises `ChildProcessError` instead of
  reporting a status that was made up, and the runner never reports a zero
  it did not get.
