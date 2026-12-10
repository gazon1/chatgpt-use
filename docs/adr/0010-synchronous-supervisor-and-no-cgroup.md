# ADR 0010 — the synchronous supervisor, the owned process group, and no cgroup

- **Status:** accepted
- **Date:** 2026-12-08
- **Issues:** #95 (the ownership backends), #96 (the bounded lifecycle) -
  answered in content, left OPEN as design references
- **Builds on:** ADR 0006 (the policy), ADR 0007 (the package), ADR 0008 (the backend)
- **Supersedes:** ADR 0009 (the Linux ownership boundary, and the async supervisor)

## Context

ADR 0009 made two decisions at once: that the shared library is ASYNCHRONOUS
and driven by Trio, and that the ownership boundary of an invocation is a
**cgroup v2** created for that invocation alone.

Both are wrong for the library this repository is building.

The library's destination is `gazon1/pgroups` (issue #1 of that
repository), and that issue says what the library IS: "a process
execution/supervision library, **not** a container runtime, cgroup manager,
service manager, shell framework, job scheduler or universal process-tree
supervisor", with an EMPTY runtime dependency list. Its second issue names
the two strategies it wants - `DirectChildOnly` and `OwnedProcessGroup` -
and its acceptance criteria end with "no cgroup, systemd, process
adoption, arbitrary PID control, pipelines or application policy is
added". A cgroup boundary and a Trio runtime are exactly those two things,
and ADR 0009 has to go back to what the consumers already use.

The cgroup boundary has a second problem that only shows up in production:
the boundary is a DIRECTORY. A supervisor that is killed leaves the empty
directory behind, and a later run has to guess whether it is empty, whether
it belongs to an invocation that is still running, and whether it may be
removed. A process group leaves nothing behind: the group id is the leader's
own pid, and a supervisor that dies takes nothing with it but its children.

And the cgroup was answering a question nobody asked. The consumers' own
contract is a POSIX process group: `chatgpt-use` starts its children with
`start_new_session=True` and stops them with `os.killpg`, and it has done
so for the whole of its life. The tracker for the port says "port it
**without semantic redesign**", and a port that changes what is stopped is
not a port.

## Decision

### The library is SYNCHRONOUS, and it is the standard library and nothing else

`run()` is called, not awaited. The orchestration is the runner's own: one
thread owns every descriptor, a `selectors` loop reads the pipes, watches
the deadline and the cancel flag, and takes the child down when the policy
says so. There is no runtime dependency at all, and no asyncio or Trio
compatibility layer: the consumer owns whatever runtime it has, and the
library does not pretend to be usable from every runtime there is.

The consumers are SYNCHRONOUS, and they stay that way: `agent-isolation`
orchestrates synchronously, and the process code of `chatgpt-use` is
synchronous. The asynchronous lifecycle of `chrome-use` is a separate
subsystem and does not make the whole process layer asynchronous. There is
no `trio.run()` inside the library - that would nest a runtime under the
caller's feet - and there is no AnyIO compromise either: a contract that is
synchronous does not need a runtime to be portable.

### The ownership boundary is a POSIX PROCESS GROUP, and nothing more

`OwnedProcessGroup` starts the child in a FRESH session, so it leads a group
of its own, and the group is stopped with `killpg`. `DirectChildOnly` starts
the child as any plain child and signals the child alone; it never calls
`killpg` at all.

There is no cgroup, no namespace and no libcontainer implementation. The
boundary of an invocation is the group it created, and the group is
identified by the leader's own pid.

The containment that a group cannot give is NOT this library's job, and it
is not lost by giving it up: `agent-isolation` owns the complete agent
session through its systemd user scope and its cgroup, and that is where a
descendant that leaves the group is stopped. A shared library that took the
whole workload's containment on itself would decide the host configuration
every consumer needs - unified cgroup v2, the delegation to create a child
cgroup, a writable `cgroup.kill`, a supported kernel - and that is a
requirement on the machine, not a promise about a process.

### A GROUP IS NOT A TREE, and the library says so

A descendant that calls `setsid()` or `setpgid()` leaves the group, and a
group kill is not a containment mechanism. This limitation is stated in the
package's own words - in `capabilities().limits`, in the README, and in the
tests - and it is not papered over with a weaker promise: the strategy is
named after what it KEEPS, so `OwnedProcessGroup` never claims to be a tree.

### The port is a PORT, and it changes no promise

The synchronous runner, the two strategies, the closed outcome vocabulary,
the one finalization path and the closed handle are the shape the consumers
already have. Nothing is redesigned on the way: the deadlines, the caps,
the drain grace and the outcomes mean what they meant before.

The contracts that are easy to lose on the way are named here, so a port
cannot lose them silently:

- **the child's stdin has three states.** A payload is written to the child,
  an inherited stdin is the CALLER's own, and a child with neither reads the
  empty device. `chatgpt-use`'s shell facade inherits the caller's stdin,
  and a port that turned it into the empty device would change what the
  command may read - so the library says the third state out loud
  (`inherit_stdin`).
- **the environment has three states.** `env=None` inherits, `env={}` is
  intentionally empty, and the two are never collapsed into one another.
- **the consumer keeps its own policy.** `agent-isolation` keeps its own
  sanitized environment, its own dry run, its own `surrogateescape`
  decoding and its own 126, 127 and 124, and it keeps `DirectChildOnly`: a
  port must not turn a direct-child stop into a group kill, which reaches
  more processes than the consumer promised. `chatgpt-use` keeps its own
  bounded capture and its own browser process lifecycle - the browser
  lifecycle is not process mechanics and does not move here.

Each adapter gets a parity test before the old implementation is removed:
a port that changes a consumer's promise is not a port.

### There is ONE lifecycle, and no second layer of it

The stop of a child is the runner's own finalization path, and the backend
answers the questions about the operating system. A separate
`stop_tree()` - a second way to end an invocation, with its own order and
its own budgets - is not ported: two lifecycle layers are two sets of bugs
and two answers to the same question.

The lifecycle is its own MODULE, and the runner is the composition. The
capture - the pipes, the payload, the byte cap and the bounded drain -
lives in `process_kit.capture`; the ONE lifecycle lives in
`process_kit.lifecycle`; the questions about the operating system live in
`process_kit.backend`; and `process_kit.runner` starts the child, waits
and hands the run over. The backend ANSWERS and the lifecycle DECIDES, so
there is one implementation of every question about the operating system:
the runner used to carry a second copy of the ownership check, the exit
check and the group kill, and two copies of one question are two answers.

THE DRAIN READS PIPES, AND ONLY PIPES. The selector the runner built
carries the pipes of the child AND the writer of the payload, and the
two are told apart by their kind: a pipe is read, and a writer is written
to. The writer is taken out of the selector and closed on every way out of
the wait - before the cleanup, and not by the cleanup - and the drain
refuses an event that does not belong to a pipe. A cleanup that took the
writer for a pipe would end in an `AttributeError` instead of the answer,
and the answer is what the caller is waiting for.

### The direct child is ASKED, and never waited for

The direct-child strategy promises that the deadline ends the WAITING, and
the implementation keeps the promise literally: the child is asked once,
without blocking, and the answer comes at that moment. A child that died
anyway is gone, and one that is still there is handed back to the caller,
who ends it. There is no second window after the deadline - not even a
small one. A window that small is still a change to the TIMING contract,
and the timing contract is the consumers'.

AND THE DIRECT CHILD IS STARTED AS A PLAIN CHILD. It inherits the caller's
session and the caller's group, exactly as any plain child does: a group
the strategy did not ask for is a promise it does not make, and the number
of the child means for the caller what it means for any other child of
that process. The owned group is the other half of the pair, and it is
given a FRESH SESSION - the group it leads is its own, and that is what
makes it ours to signal.

### The host has a PRECONDITION, and it is checked

The ownership of the owned group rests on the leader being waitable as our
child: while it is, its number - and the group it leads - are ours, and a
group kill cannot land on a stranger's processes. A process that set
`SIGCHLD` to `SIG_IGN` - or one that inherited `SA_NOCLDWAIT` - has its
children reaped by the kernel the moment they end, and nobody may wait for
them: the leader is not waitable, its exit status cannot be taken, and the
ownership of the group cannot be proved.

AND THE PROOF AND THE SIGNAL ARE IN THE SAME BREATH. The ownership is
proved where the signal is sent - `waitid(WNOWAIT)` and then the kill, two
system calls apart and nothing in between - and not somewhere earlier, so
that there is nothing between the proof and the signal that could take the
leader away. The proof does not reserve the leader against a reaper of the
caller's own: a reaper that took the leader in that breath could make the
number somebody else's by now. There is no narrower window to be had - a
process group has no handle of its own that the kernel could refuse to
reuse - so the window is as small as the operating system allows, and the
precondition of the calling process is the condition the proof rests on.

Such a host is NOT supported, and the library says so instead of guessing:
`run` refuses a process that set `SIGCHLD` to `SIG_IGN` with
`UnsupportedHost` BEFORE the child is started. The alternative - ignoring
`ECHILD` and signalling a group id that was saved earlier - would throw
away the proof that keeps the kill off a stranger, and that proof is the
reason the mechanism exists.

The OTHER two ways of losing that proof are PRECONDITIONS of the calling
process, and the library does not pretend to check what it cannot see:

- `SA_NOCLDWAIT` is the same thing as `SIG_IGN`, set from C. Python cannot
  see it, so it is a documented limit and not a checked one - the library
  does not claim that such a host was refused;
- a reaper of the caller's own that takes the status of the library's
  children loses the ownership at runtime. The library cannot ask about a
  child it no longer owns, so the group is not reached for - its number may
  be somebody else's by now - and a lost ownership is never reported as a
  cleanup that finished: the handle comes back to the caller instead.

That last one is a PRECONDITION of the calling process, and it is part of
the contract and not only of this document: the process that runs the
library must not reap the library's children. It is pinned by an
integration test with a real neighbour - a component of the same process
takes the status of the library's child while the run goes on - and the
library neither signals the group id it saved nor reports a cleanup that
finished. Sharing one process with an arbitrary reaper is not supported,
and the library says so instead of signalling a number that may be
somebody else's by now.

So the states are kept apart, and there are FOUR of them: "the child runs",
"the child ended, and we KNOW it", "somebody else REAPED it, and the
ownership of its number is lost with it", and "the QUESTION failed, and
the ownership is unproven rather than lost". The third and the fourth are
different facts, and neither of them is read as the first or the second:
the third means that nothing may be signalled any more, and the fourth
means that nothing may be signalled ON A GUESS - and that the question may
be asked again, and may be answered then.

### The GROUP is answered apart from the LEADER

A leader that ended is not a group that ended: the descendants of an owned
group stay in it after the leader left it. So the answer of the group kill
is what says whether the group may be left alone, and that answer is never
lost and never replaced by the leader's:

- a group kill that the operating system refused - a member that changed
  its credentials, and nothing in the group the caller may signal - leaves
  the group where it was. The group is handed back to the caller and its
  leader is NOT reaped: the number of that leader is what the group is
  identified by, and a group that outlives the run is a group nobody owns;
- a group kill that SUCCEEDED is not a group that is EMPTY either. The
  operating system says the signal was delivered - to at least one member
  the caller may signal - and it says nothing about a member that changed
  its credentials and refused it. So the group is asked about apart, after
  the leader is gone: the members of a group are the processes whose group
  is that number, and the ones that are still running are found in
  `/proc`. A group that still holds a member that runs is not a stopped
  group: the handle comes back, the leader stays unreaped, and the run does
  not say that the cleanup finished. A member that only waits to be reaped
  is dead and is not a survivor;
- the answer about the group is ONE OF THREE, and the third one is the
  point. A group that holds nothing that RUNS is `EMPTY`; a group that
  holds a member that runs is `ALIVE`; and a group that could not be
  LOOKED AT is `UNKNOWN`. The members are read out of `/proc`, and a
  read can fail: another user, a host with `hidepid`, a directory this
  process may not open. An entry that could not be read is a member that
  could not be RULED OUT, and a member that could not be ruled out is not a
  proof that the group is empty. So `UNKNOWN` is never reported as a
  stopped group: the handle comes back, the leader stays unreaped, and the
  run does not say that the cleanup finished. A member that RUNS beats the
  doubt about the entries that could not be read - a fact is a fact - and a
  process that went away by the time its entry was read is not a survivor
  either: that is the one read failure that IS an answer;
- a LISTING that is not the whole truth is not a look that found nothing.
  On a host whose `/proc` mount hides the processes of the other users
  (`hidepid`), a member of the group that changed its credentials is not an
  entry that could not be READ - it is an entry that is NOT THERE, and the
  walk finds nothing because the member was never in the listing. The host
  says so in the options of the mount, and the library reads them: the
  answer is then `UNKNOWN`, the handle comes back, and nobody is told that
  a group nobody could look at was stopped. On such a host the group
  strategy hands the handle back on every run, and the capability report
  says so before the run is made;
- the READER is asked about, and not by its uid: the kernel hides the other
  users' processes from a reader that may not TRACE them, so the
  capabilities of the process are read - a root inside a user namespace may
  not trace anything outside it - and a reader that may trace sees every
  process whatever `hidepid` says. The capability counts only in the
  INITIAL user namespace: a capability of a namespace of the caller's own
  reaches the processes of that namespace and not the ones of the host. And
  a mount table that cannot be read is not a proof of anything: the listing
  is reported as incomplete there too, because the answer the library may
  not give is the answer that says the group is empty;
- the look of the group is a SNAPSHOT, and a snapshot can MISS a member: the
  members are read out of `/proc`, and a member that forks while the read is
  made leaves a child the read cannot see - a new pid lands in the middle of
  the range, and the walk has already passed it. So the group that looked
  empty is asked about AGAIN, and only two looks in a row that find nothing
  running make the group empty. A group that is not confirmed empty is not a
  stopped group, whatever the leader did. A HARD STOP goes out between the
  two looks - while the ownership can still be proved, and ONCE, because
  stopping the group again says nothing the first stop did not - and that
  is what catches the child a look could not see. The look is still a look
  and not a proof: a member that forks after that stop can still leave a
  child the last look cannot see. A process group is not a containment
  mechanism, and the promise is the narrow honest one - the group is not
  left behind on purpose, and a group that could not be stopped comes back
  to the caller with its handle;
- AND A HARD STOP THAT DID NOT GO OUT IS NOT A STOPPED GROUP. The hard
  stop is refused when the ownership cannot be proved or when the signal
  is refused, and the two empty looks that follow do not take that away:
  a look is a snapshot, and a member that forked while one of them was
  taken is not in it. So a group whose hard stop was refused is not
  reported as stopped, and the handle comes back to the caller - who may
  stop the group itself;
- AND THE LOOK IS BOUNDED. The members are found by walking the listing
  of `/proc`, and the walk is work: on a host with a great many processes it
  is work that can outlast the window it belongs to. So the walk is given
  the deadline of the phase it serves and stops when the deadline is past,
  and a look that ran out of time is `UNKNOWN` and not an empty group: a
  look that did not finish, and a walk that ended late, is not a look that
  found nothing running. The bound the library promises is a bound of the
  cleanup as a whole, and a look that could break it would break the
  promise.
- the group is settled on EVERY ending, and not only on the bad ones: a run
  that finished on its own and whose capture was complete may still own a
  member - a descendant that closed the pipes it inherited and went on
  working - and a group that outlives the run is a group nobody owns. So
  the owned group is settled after the capture, whether the capture
  finished or not, and the direct-child strategy owns no group and asks
  nothing;
- a leader that ended while the group did not is not a finished cleanup,
  and `stop_left_running` does not report a stopped group while the group
  is still there - whatever happened to the leader;
- a handle that the SECOND stop made STALE is dropped: the handle comes back
  when the first attempt to stop the group did not reach it, and the second
  attempt - the hard one that settles the capture that did not finish - may
  reach it. A handle about a group that is already stopped is not the
  caller's to stop: it is dropped, and the leader is reaped, so a stopped
  run leaves no zombie behind;
- a group whose OWNERSHIP was lost is not a stopped group either: the
  leader is not waitable as our child any more, so the number the group is
  identified by may name another group. The group is left alone - reaching
  for it could stop a stranger - and the answer is False: the library does
  not report a cleanup it cannot prove.

`ECHILD` is TWO facts, and the library keeps them apart: the child is gone
- the kernel has no such child to wait for - AND the ownership of its
number is lost with it. A lost ownership is never read as a child that is
still running, and it is never read as a group that was stopped either.
The two ways of losing the ownership are not the same either: a process
that set `SIGCHLD` to `SIG_IGN` is REFUSED before the child is started,
and `SA_NOCLDWAIT` - the same thing set from C, which Python cannot see -
is a documented PRECONDITION of the calling process and not a checked one.
The library does not pretend to have refused a host it cannot recognise.

AND A QUESTION THAT FAILED IS A THIRD THING, and not a lost ownership. The
operating system could not be asked about the leader, so the library cannot
say whether it runs and cannot say that it is gone: the ownership of the
number is UNPROVEN rather than lost. Nothing is signalled on a guess - a
number that may be somebody else's by now could stop a stranger - and the
handle is NOT frozen as though the ownership were lost: it may be asked
again, and the question may be answered then.

THE HANDLE IS ASKED IN ITS OWN STATES, and the states are what two calls
agree on: one closed set - a child that runs, a leader that runs, a group
that outlived its leader, an ownership that is unproven, a thing the
library reaped, and the two ways of losing the ownership - and not a set of
flags that may contradict each other. A handle whose ownership was lost is
never signalled again, and a handle whose ownership is unproven is not
frozen as though it were lost.

AND THE HANDLE IS STOPPED BY ONE THREAD AT A TIME. The handle carries a
lock of its own, and the whole stop - the question about the leader, the
signal, the wait and the reaping - runs under it. Two threads that stop
the same handle cannot interleave: the second one finds the state the
first one left. The reaping FREES the number the group is identified by,
so a second thread that signalled the group after the first one reaped
the leader could signal a group that is somebody else's by now. A reaper
OUTSIDE the library is a different thing, and it stays a precondition of
the calling process.

### A failed cleanup is a LAST ATTEMPT, and not a surrender

An error that breaks the run still ends with the group the invocation
owns, and a leader that is gone is not a group that is gone: the
descendants of an owned group stay in it after the leader left it. So a
cleanup that failed asks the group to end once more - hard, and while the
leader is still ours - and when the group could not be reached, the handle
comes back with the error and the leader stays UNREAPED. Its number is
what the group is identified by, and a group that outlives the run is a
group nobody owns. The error that travels is still the error that broke
the run; the failure of the cleanup is reported beside it.

### The handle to a live child is CLOSED

When the signal does not take - a child that changed its uid refuses the
signal of the user that started it - the child is handed back rather than
lost. The handle carries the process itself and the ownership of the group,
and it does NOT hand them out: there is no public `process` and no public
`owns_group`. A consumer that got the process could signal it, wait for it,
poll it and reap it - four ways to take the ownership away from the library
and to disagree with it about what the invocation owns. The one operation
the handle has is `stop_left_running`, and the one thing it says is the
child's own number, for a caller that has to talk about it in a log line.

### The cleanup budgets live in ONE place, and they add up to a BOUND

The internal windows - the termination grace, the reap window, the tail
window, the settle window - are the library's own, and they live in one
module with one object. A caller does not choose them: it chooses the
deadline and the drain grace it already had, and the cleanup it gets is the
cleanup the library promises.

The promise is a BOUND: the cleanup of a run cannot take longer than the
sum of the windows, plus the caller's own drain grace. The bound is
computed by the library, and a test proves it on a real child that ignores
SIGTERM and does not stretch the cleanup.

AND THE CLEANUP HAS ONE DEADLINE. The stages do not each carry a window of
their own that they may spend on top of the others: the phase has one
monotonic deadline, every stage inside it is given what is LEFT of it, and
the cleanup as a whole cannot take longer than the bound above. A stage
that added a window of its own would push the answer past that bound
without anybody noticing - so the bound is an invariant and not a sum that
drifts when a stage is added.

### The capability report is TRUTHFUL

`capabilities(strategy)` says what the backend on this host DOES and what it
cannot do. It reports a mechanism it has actually used, and it does not
advertise a boundary it does not keep: the mechanism is
`posix_process_group`, the descendants are stopped only while they stay in
the group, and the limits are in words rather than in a footnote. The
boolean is named after what the strategy DOES and not after what it
achieves: `signals_process_group` says that a group is signalled, and
not that every descendant is stopped. And the report is per READER and not
only per strategy: the limit of the LISTING belongs to the reader that
does the listing, so it is named where the listing is not the whole truth
for this process - a report that named it for a reader that sees every
process would refuse a strategy the host supports, and promise a doubt that
is not there.

### The implementation lives HERE, and it is the SOURCE of the move

Two of the issues that govern this work - #95 and #96 - carry an update
from 2026-12-08: the implementation is tracked in `gazon1/pgroups` #2 and
#3, and it is not to be duplicated in this repository. The move plan that
came with them is `gazon1/pgroups` #4, and it says where the code is and
what happens to it. Its own words:

- "Source package: `gazon1/chatgpt-use/packages/process-kit`" - the source
  of the move is THIS directory.
- "Move the neutral package modules and their focused real-process tests
  from `chatgpt-use/packages/process-kit` into a conventional src-layout
  project here" - the move is a MOVE, and the same issue says "Do not
  reimplement the package from scratch".
- step 8: "Remove the copied package from chatgpt-use only after both
  consumers use the released artifact and the repository test suite no
  longer relies on its source path" - so the copy stays here until the
  consumers are wired to the released artifact (chatgpt-use #85 and
  agent-isolation #86), which has not happened yet.

So this repository holds the ONE implementation, and it holds it because
the destination's own plan says it is the source. `gazon1/pgroups` has no
source at all today - a licence and a `.gitignore` - so there is no second
copy to drift from this one, and there is nothing to drift FROM.

THE MOVE IS TRACKED, AND IT IS NOT DONE HERE. `gazon1/pgroups` #4 has
eight steps and every one of them is still open: the modules and their
tests move into a src-layout project there (1), the agreed API comes with
them (2), the runtime dependencies stay empty (3), the matrix is Linux and
Python 3.12 (4), the destination gets its own tooling, lockfile, smoke
tests and versioning (5), the wheel and the sdist are built and installed
in a clean environment (6), an IMMUTABLE VERSION IS PUBLISHED (7), and
only THEN is the copy removed from here (8). Step 8 is the one that
decides where the code lives, and it names its own condition: the copy
comes out of this repository when both consumers use the released artifact
and the repository test suite no longer relies on the source path.

Step 7 is the gate, and it is the destination's own: a release is cut
from the destination repository, and the credentials that publish it live
there and not here. So the copy stays here until that release exists and
the consumers pin it - and the repository that holds the only
implementation in the meantime is the one whose CI builds it, installs
it and runs its real-process tests on every change. The move is not this
PR's work, and this PR does not pretend to have done it.

WHAT THE ISSUES FORBID IS A SECOND IMPLEMENTATION, and a second
implementation is not what this is. The package here is not a rival of
`pgroups` #2 and #3: it is the code those issues describe, in the shape
they describe, and the move plan names it as the thing that will be moved
once the consumers use a released artifact. The copy is removed from here
when that happens - and until then, the repository that holds the only
implementation is the one that is gated, built and tested by CI.

THE TWO ARE NOT IN CONFLICT, and the division is the destination's own:
`pgroups` #2 and #3 own the RUNTIME MECHANICS - the two strategies, the
deadline, the ownership and the finalization - and `pgroups` #4 owns the
package extraction, the build and the release. The mechanics are here, in
the shape #2 and #3 describe, and #4 says they will be MOVED, not written
again. A second implementation would be a second copy of the mechanics in
the other repository; there is no such copy, and #4 forbids making one.

### The DECISION #95 made, and the decision THIS ADR makes, are not the same one

#95 made a DECISION about where the implementation is tracked and who owns
it. Its update of 2026-12-08 says: "Implementation work has been moved to
`gazon1/pgroups` #2", and "This issue is closed as a duplicate so there is
one implementation backlog and one source of truth." That decision is NOT
reopened here, and nothing in this PR contradicts it:

- there is ONE implementation backlog, and it is `gazon1/pgroups` #2 and
  #3 - the runtime mechanics;
- THIS repository opens NO mechanics backlog of its own. What it tracks is
  the design references (#95 and #96) and the consumer wiring (chatgpt-use
  #85 and agent-isolation #86). The mechanics are not specified twice, and
  an issue here does not become a second place where they are specified;
- there is ONE implementation of the mechanics, and `gazon1/pgroups` has no
  source at all today - a licence and a `.gitignore`.

WHAT THIS ADR DECIDES is a smaller and different thing: WHERE the code sits
between now and the move, and who moves it. The answer is the destination's
own plan (`gazon1/pgroups` #4), and it is a plan, not an opinion: this
directory is the SOURCE package of the move, the move is a move ("Do not
reimplement the package from scratch"), and step 8 of #4 keeps the copy
here until both consumers use the released artifact - chatgpt-use #85 and
agent-isolation #86, which are not done.

SO THE TWO DECISIONS MEET LIKE THIS: the IMPLEMENTATION OWNERSHIP is
`gazon1/pgroups`'s, and it stays there; the CODE is here until #4 moves it;
and #4 is the issue that does the moving, by MOVING the package and not by
writing it again. The risk that two repositories grow competing backlogs is
answered by the rule above and by the other one: a change to the mechanics
made here is a change to the SOURCE package of the move, and it is carried
to `gazon1/pgroups` by that move - it does not open a second backlog there,
and it does not leave one here.

## Consequences

- **The package is synchronous and dependency-free again.** The Trio
  dependency, the `pytest-trio` plugin and the asynchronous API are gone,
  and the runtime dependency list of the package is EMPTY - which is what
  `pgroups` issue #4 asks for and what the wheel smoke test proves.
- **The issues are answered in CONTENT, and they stay OPEN as design
  references.** #95 asks
  for the ownership backends on THIS contract - two explicit strategies and
  one narrow backend module - and #96 asks for a bounded lifecycle with one
  finalization path. Both are here, in the synchronous shape that #81 and
  `pgroups` #1, #2 and #3 describe, and neither issue needed its contract
  changed to be answered. Neither is CLOSED by this work: they stay open as
  the design references they are, and the implementation backlog lives in
  `gazon1/pgroups` #2 and #3. A cgroup boundary, if a consumer ever wants
  one, is a separate decision with its own issue - not an amendment of
  these two.
- **The strategies keep the names they had.** `OwnedProcessGroup` and
  `DirectChildOnly` are the two strategies of ADR 0008, and they are the two
  strategies of `pgroups` issue #2. The version stays `0.2.0`: the public
  API of the package is not changed by this decision, and the package is not
  published yet, so no consumer pins the old shape.
- **The package stays in THIS repository for now.** Moving it to
  `gazon1/pgroups` is that repository's issue #4, and it happens when the
  name and the owner are confirmed. Until then it is developed, gated and
  built here. That issue names THIS directory as the source package - "Move
  the neutral package modules and their focused real-process tests from
  `chatgpt-use/packages/process-kit` into a conventional src-layout project
  here", and it says "Do not reimplement the package from scratch": the move
  is a MOVE, and this repository holds the ONE implementation until it
  happens. The other repository holds no source at all, so there is no
  second copy to drift from this one - and the copy is removed from here
  only after both consumers use the released artifact (#4, step 8), which
  is not the case yet. The decision above says the same thing in full: the
  implementation lives here because the destination's own plan names this
  directory as its source, and what #95 and #96 forbid is a SECOND
  implementation - not the one the move plan will carry away.
- **The documents that described the other shape are superseded.** ADR 0009
  is marked superseded, and the README, the changelog and the package's own
  tests describe the synchronous runner and the owned process group.
- **The escape limitation is a documented promise, not a defect.** A
  descendant that leaves the group survives, and the library says so in
  three places rather than in one.

## Rejected

- **A cgroup v2 boundary.** It is a container-runtime mechanism, the
  destination issue forbids it, and it leaves a directory behind when the
  supervisor is killed - a thing a later run has to guess about.
- **A weaker fallback when the cgroup is not there.** A caller that asked
  for a boundary would get a group and no way to tell, which is the
  disagreement this library exists to prevent.
- **Trio, and an asynchronous API.** The runtime dependency list is empty by
  the destination's own requirement, and the consumers are synchronous.
- **A `stop_tree()` of the consumer's own.** The consumer already stops the
  group it created; a second layer of lifecycle is a second set of bugs.
- **The public `process` and `owns_group` on the handle.** They let a
  consumer take the ownership away from the library.
- **Keeping the cgroup's capability probe.** A probe that opens a file and
  writes nothing proves that the file is there and not that the operation
  works; a probe that claims a capability must exercise the operation it
  advertises. The library has no such probe to keep, because it has no
  boundary that needs one.
- **Ignoring `ECHILD` and signalling the group id that was saved
  earlier.** It would keep the library running in a mode where the
  ownership of the group cannot be proved, and a group kill that cannot be
  proven is a group kill that may land on a stranger. The host is refused
  instead, and the refusal says why.

## Next

- The move to `gazon1/pgroups` (`pgroups` issue #4), and the consumer
  migrations that follow it.
