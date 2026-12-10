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

## [Unreleased]

The lifecycle is split out of the runner, the answer about the group is one
of three, and the ownership of a number is not lost by a question that
failed. The public API does not change.

### Changed

- THE DRAIN READS PIPES, AND ONLY PIPES. The selector the runner built
  carries the pipes of the child AND the writer of the payload, and the
  two are told apart by their kind: a pipe is read, and a writer is
  written to. The writer is taken out of the selector and closed on every
  way out of the wait - before the cleanup, and not by the cleanup - and
  the bounded drain refuses an event that does not belong to a pipe. A
  cleanup that took the writer for a pipe would end in an
  `AttributeError` instead of the answer, and the answer is what the
  caller is waiting for.
- THE REPORT IS PER READER, AND NOT ONLY PER STRATEGY. The limit of
  the LISTING belongs to the reader that does the listing: a reader that
  may trace every process sees what a reader that may not cannot see, so
  the limit of the listing is named only where the listing is not the whole
  truth for THIS process. A report that named it for a reader that sees
  everything would refuse a strategy the host supports.
- THE DIRECT CHILD IS STARTED AS A PLAIN CHILD, and the test says so: it
  inherits the caller's session and the caller's group, exactly as any
  plain child does. The owned group is given a fresh session, and that is
  what makes the group it leads ours to signal.
- A HARD STOP THAT DID NOT GO OUT IS NOT A STOPPED GROUP. The hard stop
  between the two looks at the group is refused when the ownership cannot
  be proved or when the signal is refused, and the two empty looks that
  follow do not take that away: a look is a snapshot, and a member that
  forked while one of them was taken is not in it. So a group whose hard
  stop was refused is not reported as stopped, and the handle comes back
  to the caller - who may stop the group itself.
- The PRECONDITION OF THE CALLING PROCESS IS PART OF THE CONTRACT. The
  process that runs the library must not reap the library's children: a
  neighbour that takes the status of the library's child takes the
  ownership of its number with it, and the group it led may be another
  group's by now. The library neither signals the group id it saved nor
  reports a cleanup that finished, and the handle comes back. It is
  pinned by an integration test with a real neighbour, and sharing one
  process with an arbitrary reaper is not supported.
- The reasoning is written down ONCE. The guarantees and their limits are
  in ADR 0010 and in the README, and the docstring of a function says the
  contract of that function - so a change of the contract does not have to
  be made in half a dozen texts at the same time.

- The HANDLE IS STOPPED BY ONE THREAD AT A TIME. The handle carries a lock
  of its own, and the whole stop - the question about the leader, the
  signal, the wait and the reaping - runs under it, so two threads that
  stop the same handle cannot interleave. The reaping frees the number the
  group is identified by, and a second thread that signalled the group
  after the first one reaped the leader could signal a group that is
  somebody else's by now. A reaper outside the library is a different
  thing, and it stays a precondition of the caller.
- The PROOF OF THE OWNERSHIP AND THE SIGNAL ARE IN THE SAME BREATH.
  The ownership of the group is proved where the signal is sent -
  `waitid(WNOWAIT)` and then the kill, two system calls apart and nothing
  in between - and not somewhere earlier, so that there is nothing between
  the proof and the signal that could take the leader away. The proof does
  not reserve the leader against a reaper of the caller's own, and the
  window it leaves is as small as the operating system allows: the caller
  must not reap the library's children, and that precondition is the
  condition the proof rests on.
- The LOOK at the group is BOUNDED. The members of a group are found by
  walking the listing of `/proc`, and that walk is work: on a host with a
  great many processes it is work that could outlast the window it
  belongs to. The walk is now given the deadline of the phase it serves
  and stops when the deadline is past, and a look that ran out of time is
  `UNKNOWN` - a look that did not finish is NOT a look that found nothing
  running, and neither is a walk that ended late - so the cleanup keeps the
  bound it promises.
- The runner is COMPOSITION, and the lifecycle is its own module. The
  capture - the pipes, the payload, the byte cap and the bounded drain -
  lives in `process_kit.capture`, and the ONE lifecycle - the stop, the
  drain, the settling of the group, the reaping of the leader and the
  finalization - lives in `process_kit.lifecycle`. The backend answers the
  questions about the operating system and the lifecycle decides what they
  mean, so every one of those questions has ONE implementation: the runner
  used to carry a second copy of the ownership check, the exit check and
  the group kill.
- The answer about the group is ONE OF THREE. The group is `EMPTY` when
  every member was looked for and none of them runs, `ALIVE` when a
  member that runs was found, and `UNKNOWN` when the members could not be
  looked for, or one of them could not be read. An entry that could not be
  read is a member that could not be ruled out, and it is not a proof that
  the group is empty: so `UNKNOWN` is never reported as a stopped group,
  the handle comes back to the caller, and the leader stays unreaped. A
  member that runs beats the doubt about the entries that could not be
  read, and a process that went away by the time its entry was read is not
  a survivor.
- A QUESTION THAT FAILED IS NOT A LOST OWNERSHIP. `ECHILD` means somebody
  else reaped the child: the ownership of its number is lost with it, and
  nothing may be signalled any more. A question that failed means the
  library cannot ask about the child at this moment: the ownership is
  UNPROVEN rather than lost, nothing is signalled on a guess, and the
  handle may be asked again - the question may be answered then. The two
  are kept apart, and neither of them is read as a group that was stopped.
- The handle is asked in its OWN STATES, and the states are what two calls
  agree on: one closed set - a child that runs, a leader that runs, a group
  that outlived its leader, an ownership that is unproven, a thing the
  library reaped, and the two ways of losing the ownership - and not a set
  of flags that may contradict each other. A handle whose ownership was
  lost is never signalled again, and a handle whose ownership is unproven
  is not frozen as though it were lost.
- The cleanup has ONE DEADLINE. The stages do not each carry a window of
  their own that they may spend on top of the others: the phase has one
  monotonic deadline, every stage inside it is given what is LEFT of it,
  and the cleanup cannot take longer than the bound the package documents.
- A LISTING THAT IS NOT THE WHOLE TRUTH IS NOT AN EMPTY GROUP. On a host
  whose `/proc` mount hides the processes of the other users (`hidepid`),
  a member of the group that changed its credentials is not an entry that
  could not be READ - it is an entry that is NOT THERE, and the walk finds
  nothing because the member was never in the listing. The host says so in
  the options of the mount, and the library reads them: the answer is then
  `UNKNOWN`, the handle comes back, and nobody is told that a group nobody
  could look at was stopped. On such a host the group strategy hands the
  handle back on every run, and `capabilities()` says so before the run.
- THE READER IS ASKED ABOUT, AND NOT BY ITS UID. The kernel hides the
  other users' processes from a reader that may not TRACE them, so the
  capabilities of the process are read - a root inside a user namespace may
  not trace anything outside it - and a reader that may trace sees every
  process whatever `hidepid` says. The capability counts only in the
  INITIAL user namespace: a capability of a namespace of the caller's own
  reaches the processes of that namespace and not the ones of the host.
  And a mount table that cannot be read is not a proof of anything: the
  listing is reported as incomplete there too, because the answer the
  library may not give is the answer that says the group is empty.

## [0.2.0] - 2026-12-08

The platform backend, the capability report and the one finalization path
(issues #95 and #96). The public API grows: `capabilities` and
`Capabilities` are new. The library is SYNCHRONOUS and the standard
library and nothing else, and the ownership boundary of an invocation is a
POSIX PROCESS GROUP - not a cgroup (ADR 0010).

### Added

- `run(..., inherit_stdin=True)` - the third state of the child's stdin. A
  payload is written to the child, an inherited stdin is the CALLER's own,
  and neither gives it the empty device. A consumer whose child inherits the
  caller's stdin cannot be ported onto a library that knows only the two
  other states, and the port must not change what the command may read.
- `process_kit.backend` - the platform backend, behind one narrow module:
  the spawn options a strategy needs, the signals it may send, the way a
  group is stopped, and the questions that have to be asked of a leader
  without reaping it. The runner asks the backend questions and does not
  call the operating system itself, so a second platform is a second module
  and not a second runner.
- `capabilities(strategy)` and `Capabilities` - what the backend on this host
  does for a strategy, and what it cannot do: the mechanism it uses, whether
  it signals the process group, and the limits it has - a descendant that
  leaves the group on its own is not stopped, a group kill reaches at least
  one member and not every one - and a group that still holds a member that
  runs comes back to the caller - and the direct-child strategy signals one
  process and is not waited for.
- `UnsupportedHost` - the host is in a mode the library cannot support, and
  the run is REFUSED in it instead of made on a guess. A process that set
  `SIGCHLD` to `SIG_IGN` has its children reaped by the kernel: the leader
  is not waitable, its exit status cannot be taken, and the ownership of the
  group cannot be proved - so a group kill could land on a stranger's
  processes. The refusal comes before the child is started, and it says why.
  `SA_NOCLDWAIT` is the same thing set from C, and Python cannot see it: it
  is a documented limit and not a checked one - a PRECONDITION of the
  calling process, which the library does not pretend to have checked.
- `process_kit.budgets` - the windows the runner spends on its own - the
  termination window, the reap window, the tail window and the settle
  window - in ONE place, and the BOUND they add up to. The bound is a
  number the library computes and a test checks on a real child that
  ignores SIGTERM, so the cleanup of a run is never open ended. The windows
  are the runner's own and are not part of the public contract: a caller
  names the deadline and the drain grace it already had, and the cleanup it
  gets is the cleanup the library promises.
- `LeftRunning.stands_for_group` - which of the two the handle is. A handle
  that stands for the GROUP is what is left of an invocation whose leader
  has ended while the members of its group are still there; a handle that
  stands for a CHILD is a child that is still running. The two are different
  facts about what the caller owns, and the caller asks this one.

### Changed

- The report says what the strategy DOES and not what it achieves: the
  boolean is `signals_process_group` now, because a group signal reaches
  the members that are still IN the group and promises nothing about the
  descendants that walked out of it.
- The direct child is ASKED once and never waited for: the deadline ends
  the waiting, and nothing after it adds a second - not even a small one. A
  window that small is still a change to the timing contract, and the
  contract is the consumers'. A child that is still there when the answer
  comes is handed back, and the caller ends it.
- The handle to a child that refused the signal is CLOSED. `LeftRunning`
  holds the process and the ownership of the group and does NOT hand them
  out: there is no public `process` and no public `owns_group`. A consumer
  that got the process could signal it, wait for it, poll it and reap it -
  four ways to take the ownership away from the library and to disagree with
  it about what the invocation owns. The one operation the handle has is
  `stop_left_running`, and the one thing it says is the child's own number.
- The termination grace is the RUNNER's window and not a parameter of a
  command: it is a stage of the cleanup, and the runner keeps it. The one
  window a caller names is the drain grace, because that one changes what
  the caller SEES.
- There is NO cgroup, no namespace and no service manager. The boundary of
  an invocation is the process group it created, and the group is
  identified by the leader's own number - so a supervisor that is killed
  leaves nothing behind but its children, and no directory for a later run
  to guess about. A group is not a tree: a descendant that leaves the group
  is not stopped, and the report says so.
- The owned group is asked to END before it is killed: the stop is a bounded
  graceful escalation (SIGTERM, the grace, SIGKILL) and not a single hard
  kill, so a child that can shut itself down cleanly is allowed to. The
  ownership of the group is PROVED AGAIN before the kill: the grace is a
  delay, and a leader that somebody else reaped in the meantime has a
  number that may be somebody else's now.
- The stop of the GROUP is answered on its own, and the end of the LEADER is
  never read as the end of the group. A group kill that the operating system
  refused leaves the group where it was, and the run hands the group back
  with its leader unreaped: the number of that leader is what the group is
  identified by, and the caller may still have to stop it.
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

- `ECHILD` is TWO facts, and the library kept them apart: the child is
  gone - the kernel has no such child to wait for - AND the ownership of
  its number is lost with it. A lost ownership is never read as a child
  that is still running, and it is never read as a group that was stopped:
  the group is asked about apart, and a group that cannot be reached is not
  called stopped. A run that loses the ownership says so in an error that
  names the reason, and the handle of the group comes back with it.
- A group kill that SUCCEEDED is not a group that is EMPTY. The operating
  system says the signal was delivered - to at least one member the caller
  may signal - and it says nothing about a member that changed its
  credentials and refused it. The end of the leader said nothing about the
  group either, so the run reported a finished cleanup while a member of the
  group was still working, and nobody held the handle to it. The group is
  now asked about apart, after the leader is gone: the members of a group
  are the processes whose group is that number, and the ones that are still
  running are found in `/proc`. A group that still holds a member that runs
  is not a stopped group - the handle comes back, the leader stays unreaped,
  and `stop_left_running` does not report a stopped group while the group is
  still there. A member that only waits to be reaped is dead and is not a
  survivor, and a member this process may not SEE - another user, on a host
  with `hidepid` - cannot be found: that is a limit of the report and not a
  checked one.
- The look of the group is a SNAPSHOT, and a snapshot can MISS a member: the
  members are read out of `/proc`, and a member that forks while the read is
  made leaves a child the read cannot see - a new pid lands in the middle of
  the range, and the walk has already passed it. So the group that looked
  empty is asked about AGAIN, and only two looks in a row that find nothing
  running make the group empty. A member that forked between the two looks
  is found by the second one, and the group comes back with the handle
  instead of being reported as stopped. The two looks are separated by a
  HARD STOP - it goes out while the ownership can still be proved, and it
  goes out ONCE - and that is what catches the child that neither look
  could see. The look is still a look and not a proof: a member that forks
  after that stop can still leave a child the last look cannot see. A
  process group is not a containment mechanism, and the promise is the
  narrow honest one - the group is not left behind on purpose, and a group
  that could not be stopped comes back with its handle.
- The group that outlived a SUCCESSFUL run is settled now. The capture
  finished and the child exited on its own, and the group was left alone: a
  descendant that closed the pipes it inherited and went on working
  outlived the run that started it, and nobody held the handle to it. The
  owned group is settled after the capture on EVERY ending - the deadline,
  the capture that did not finish, and the successful exit - and a group
  that could not be stopped comes back with its handle and its leader
  unreaped.
- A handle that the SECOND stop made STALE is dropped. The handle comes back
  when the first attempt to stop the group did not reach it, and the second
  attempt - the hard one that settles the capture that did not finish - may
  reach it: then the group is stopped, and a handle about a group that is
  already stopped is not the caller's to stop. The handle is dropped and the
  leader is reaped, so a stopped run does not leave a zombie behind for the
  caller to clean up.
- A cleanup that FAILED now makes a LAST ATTEMPT at the group the
  invocation owns: the group is asked to end once more - hard, and while
  the leader is still ours - because a leader that is gone is not a group
  that is gone, and the descendants of an owned group stay in it after the
  leader left it. A group that could not be reached comes back with the
  error, and the leader stays UNREAPED: its number is what the group is
  identified by, and a group that outlives the run is a group nobody owns.
  The error that broke the run is still the error that travels.
- The leader is reaped when the CLEANUP ITSELF failed: a child that is gone
  and not reaped stays behind as a zombie, and a cleanup that stumbled is not
  a reason to leave one behind.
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
- The answer of the group kill was LOST, and a leader that ended was read as
  a group that ended. The stop of the group is what says whether the group
  may be left alone: a group that could not be stopped is handed back, with
  its leader unreaped, and `stop_left_running` does not report a stopped
  group while the group is still there - whatever happened to the leader.
  The end of the leader and the stop of the group are two facts, and they are
  asked apart all the way to the caller.
- `ECHILD` is not a proof of anything. "The child ended and we know it" and
  "we cannot ask about the child any more" are two different facts, and the
  second one - somebody else reaped the child - is not a successful cleanup:
  the ownership of the group is lost with the leader, the group is not
  reached for (its number may be somebody else's by now), and the handle
  comes back to the caller. `stop_left_running` answers `False` for such a
  handle: the library cannot prove that the group is stopped, and it does
  not say that it is.
- A child that died on its own is not signalled again, and the stop of the
  direct child goes through `os.kill` and not through `Popen.kill()`: the
  poll that `Popen.kill()` does first would REAP the leader, and a reaped
  number may be handed to somebody else.
- The two ways of losing the ownership are pinned by REAL processes now. A
  host that set `SIGCHLD` to `SIG_IGN` is refused BEFORE the child is
  started - and the test proves it with a marker file the child would have
  written, so a refusal that came after the spawn would fail it. A host
  that inherited `SA_NOCLDWAIT`, the same thing set from C, is NOT refused:
  the library cannot see the flag, and the test says what happens instead.
  The ownership is lost with the leader, the group is not reached for (its
  number may be somebody else's by now), the run says the status was taken
  by another reaper, and the handle of the group comes back with the error.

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
