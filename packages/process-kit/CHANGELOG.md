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

## [0.3.0] - 2026-12-08

The Linux ownership boundary and the async supervisor (ADR 0009). The
contract is fixed before the code moves, and the code that follows it.

### Added

- The ownership boundary is a CGROUP v2, created for the invocation alone.
  The parent is placed in it BEFORE it executes the command - the child
  moves itself between the fork and the exec, so there is no window, not
  even a short one, in which the command runs outside the boundary - and
  every descendant the command creates inherits it. A descendant that calls
  `setsid()` or `setpgid()` changes its session and its process group, and
  it does NOT leave the boundary: a cgroup is a property of the PROCESS,
  and a process group is a group a descendant can walk out of.
- `process_kit.backend` asks the operating system the questions the runner
  needs answered: is a boundary available here, can one be created, is it
  empty, who is inside it, and how is it removed. The runner does not call
  the operating system itself.
- The adversarial process-tree suite: real trees of real processes, on
  real boundaries - a parent that ends before its child, a child that
  ignores SIGTERM, a grandchild that outlives both, a descendant that left
  its session, a descendant that holds a pipe open, two invocations that run
  side by side - and each case ends with the same check: no descendant, no
  boundary and no descriptor left behind.
- Every signal is addressed by a PIDFD - a descriptor that refers to the
  PROCESS and not to its number - and the process behind the descriptor is
  checked to be inside the boundary before the signal goes out. A number
  that was read a moment ago may belong to somebody else by then, and the
  cgroup does not change that.

### Changed

- The contract is LINUX ONLY, and it says so: one platform, one backend
  module, no cross-platform abstraction and no backend registry.
- The two strategies are renamed after what they keep: `DirectChildOnly` is
  `DirectChild`, and `OwnedProcessGroup` is `OwnedProcessTree`. The owned
  strategy owns a TREE and not a group: the boundary is a cgroup v2 created
  for the invocation, the parent is placed in it BEFORE the command runs, and
  a descendant that calls `setsid()` or `setpgid()` is still inside it.
- The tree strategy REFUSES the spawn when the boundary cannot be created.
  There is no fallback to a process group: a fallback that keeps the
  promise's words and drops its meaning is worse than a refusal, because the
  caller cannot see it. The direct-child strategy needs no cgroup and keeps
  working without one.
- The API is ASYNCHRONOUS: `run` is awaited, and the library never calls
  `trio.run()` - the consumer owns the runtime. The selector loop, the
  polling readers, the hand-written timers and the cancellation flag are
  gone; Trio's readers, cancel scopes and nursery are what the runner uses.
- The states are separate facts - the parent exited, the parent was reaped,
  the boundary is empty, stdout reached EOF, stderr reached EOF, the readers
  stopped - and the budgets are separate too: the execution deadline, the
  graceful termination, the force termination, the reap, the pipe drain, the
  reader shutdown and the boundary cleanup each have their own.
- `RawResult.cleanup_error` - a failure of the CLEANUP, and not of the run:
  a boundary that could not be removed is reported beside the outcome, and
  never over it.
- The child is placed into the boundary by the PARENT, through a gate: the
  child starts as a small launcher that waits, the parent moves it into the
  boundary and only then lets it execute the command. The fork runs no
  Python code, so a callback after the fork cannot hang in a mutex that
  another thread was holding.
- The emptiness of a boundary is asked of the kernel's own `cgroup.events`:
  the kernel does not list a process that ended and was not reaped, so a
  boundary that holds only a zombie is empty and can be removed.
- The force kill is the kernel's own `cgroup.kill` and NOTHING ELSE, and
  the capability is asked of the boundary that is used - not of the cgroup
  of the caller. A sweep of the members, one process at a time, is safe
  against a reused number and is a different mechanism with a different
  promise: a process
  that forks during the sweep may survive it. So a host whose kernel has no
  `cgroup.kill` (Linux 5.14 and newer) is NOT given a weaker tree - the
  tree strategy is REFUSED there, and the direct-child strategy keeps
  working, because it promises nothing about descendants.
- The direct child's signal goes out by DESCRIPTOR too. The descriptor
  that refers to the child is opened while the child is certainly ours -
  it was just started and nobody has reaped it - so a number that was
  freed and given to somebody else cannot be hit by accident.
- The runtime requirements are spelled out, with the kernel each of them
  needs: unified cgroup v2 (Linux 5.7), the pidfd calls (Linux 5.3), and
  the kernel's own cgroup.kill (Linux 5.14).

### Fixed

- The terminate grace is the TREE's window and not the parent's. The grace
  used to end with the leader, and a leader that ended the moment it was
  asked ended the wait: a descendant that was shutting itself down cleanly
  was killed in the same breath, and a descendant that outlived a parent
  which had already exited - the case this library cares about most - got
  no grace at all. The whole window now passes, whatever the parent does.
- A reader that was still waiting when the run closed the pipes no longer
  fails the run: the capture ended because the run said so, and that is not
  a pipe that failed.
- A supervisor that fails now leaves no child behind: the tree is settled on
  the way out, the parent is reaped even when the task that reaps it is the
  one that failed, and the boundary is removed.
- The exception that broke the run is the one that travels: a nursery that
  reports a single failure is unwrapped, and a nursery that reports several
  is passed on as the group it is.
- A boundary that cannot be READ is not an empty one: every error but the
  absence of the boundary is a cleanup failure now, and not a cleanup that
  reported a success it did not observe.
- A refused `cgroup.kill` is not replaced by a sweep of the members: the
  cleanup reports the failure, because a sweep is a different mechanism
  with a different promise.
- The capability probe leaves nothing behind, and a probe that could not be
  removed is a host that says no - and not a check that passed.
- The mount table is read with the ROOT of the mount as well as its mount
  point, so a subtree that is mounted somewhere else and a cgroup namespace
  are found where they are.
- A refused `cgroup.kill` is reported as a cleanup failure of the run and
  not as an exception that replaces the outcome.
- The finalization is not finished before it is finished. The flag that
  says "this run was settled" is set at the END of the cleanup and not at
  the beginning, so a cleanup that stumbled half way through can settle
  again - and the stages that did not run yet are exactly the ones that
  hold the descriptors, the readers and the boundary. A stage that FAILS
  does not stop the stages after it either: every stage is guarded, and
  the failures are collected instead of replacing one another.
- The cleanup failures are COLLECTED: `RawResult.cleanup_error` is the
  FIRST of them - the cause the others follow from - and the new
  `RawResult.cleanup_errors` is every one of them, in the order they
  happened. The refusal of a kill is the reason a boundary was left
  behind, and it does not disappear because the boundary was the last
  thing that failed.
- The direct child answers AT THE DEADLINE. It used to be waited for
  after the deadline - up to four hundred milliseconds of a reap and a
  drain - while the strategy promises that the deadline ends the waiting.
  A child that refused the signal is not waited for at all now, and a
  child that took it is looked at for a tenth of a second.
- `stop_left_running` no longer hides a boundary that could not be
  removed, and it no longer stops only the leader: the leader may be gone
  while a descendant is still inside the boundary, and that descendant is
  what the caller asked to be gone. A boundary that is still there is an
  ERROR now, and not a child that was stopped.
- The capability check opens `cgroup.kill` for writing before it promises
  it: a file that is there and may not be written is not a capability, and
  the kill would fail with EACCES at the moment it is needed. A host whose
  kill cannot be written is refused, and it says why.
- A spawn that fails leaves nothing behind. The boundary is created before
  the pipes, and the pipes were made outside the cleanup: a pipe that
  could not be made left the boundary behind, and the first pipe stayed
  open when the second one failed. Everything after the boundary is made
  is inside ONE cleanup now.
- A gate that could not be opened is a spawn that failed, and not a
  command that chose 126: the launcher writes a marker of its own when it
  is never released, and the marker is what the runner reports.
- The mount that is used is the one that EXPOSES the cgroup of this
  process, and the most specific of those: the first `cgroup2` mount of
  the table is not necessarily the one this process belongs to.
- The handle is about the INVOCATION, and not about the leader alone. A
  leader that ended is not the end of the tree it started: a descendant
  that is still inside the boundary belongs to nobody now, and the caller
  has to own it. So a tree that is not over is handed back even when its
  leader ended and chose its exit status - the handle carries the
  boundary, and the boundary is what stops it. The outcome says how the
  leader ended, and the handle says what is still running.

## [0.2.0] - 2026-12-08

The platform backend, the capability report and the one finalization path
(issues #95 and #96). The public API grows: `capabilities` and
`Capabilities` are new, and `OwnedProcessGroup` takes a new field.

### Added

- `process_kit.backend` - the platform backend, behind one narrow module:
  the spawn options a strategy needs, the signals it may send, the way a
  group is stopped, and the questions that have to be asked of a leader
  without reaping it. The runner asks the backend questions and does not
  call the operating system itself, so a second platform is a second module
  and not a second runner.
- `capabilities(strategy)` and `Capabilities` - what the backend on this host
  does for a strategy, and what it cannot do: the mechanism it uses, whether
  it stops the descendants, and the limits it has - a descendant that leaves
  the group on its own is not stopped, a group kill reaches at least one
  member and not every one, and the direct-child strategy signals one
  process and is not waited for.
- `OwnedProcessGroup.terminate_grace` - how long the owned group is given to
  end by itself after it has been asked to with SIGTERM, before the
  survivors are killed with SIGKILL. Zero is the hard stop the caller asked
  for. The grace is bounded, so the escalation cannot run for ever.

### Changed

- The owned group is asked to END before it is killed: the stop is a bounded
  graceful escalation (SIGTERM, the grace, SIGKILL) and not a single hard
  kill, so a child that can shut itself down cleanly is allowed to. The
  ownership of the group is PROVED AGAIN before the kill: the grace is a
  delay, and a leader that somebody else reaped in the meantime has a
  number that may be somebody else's now.
- ONE finalization path: a normal exit, a timeout, a cancellation, a byte
  cap that reached the child, a pipe that failed under the reader, a capture
  that never finished and a CONTEXT EXIT - an exception on the way out - all
  end in the same place, and they end in the same order - the child is
  stopped the way the strategy promised, the pipes are given their bounded
  window, the group that outlived the child is settled, and the leader is
  reaped last. The stops are idempotent: a stop that finds nothing to stop
  is not a failure. A context exit is one of the endings and not a way
  around them: the error that broke the run is the one that travels, and a
  failure of the cleanup is reported beside it and never over it.

### Fixed

- The terminate grace is the GROUP's window and not the leader's. The
  escalation waited for the LEADER to end, and a leader that ends the
  moment it is asked ended the wait: a descendant that was shutting
  itself down cleanly was killed in the same breath, and a descendant that
  outlived a leader which had already exited got no grace at all. The whole
  window now passes, whatever the leader does - the descendant is what the
  grace is for. The ownership is still proved before every signal, and the
  leader is still not reaped before the kill.
- The group that is settled a second time - after a capture that did not
  finish - is no longer asked to end again: the first contact already gave
  it the grace, and the second one is the hard stop, so the cleanup budget
  is not spent twice.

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
