# ADR 0009 — the Linux ownership boundary, and the async supervisor

- **Status:** superseded by ADR 0010 (the synchronous supervisor, the owned
  process group, and no cgroup)
- **Date:** 2026-12-08
- **Builds on:** ADR 0006 (the policy), ADR 0007 (the package), ADR 0008 (the backend)
- **Supersedes:** the "cgroups, a subreaper or a process reaper" paragraph of
  ADR 0008's *Rejected*, and ADR 0008's "the strategies keep their names".

> **Superseded.** The cgroup v2 boundary and the Trio runtime of this
> decision are both withdrawn. The library is synchronous and standard
> library only, the ownership boundary is a POSIX process group, and a
> group is not a tree - ADR 0010 says what replaced each part of this
> decision and why. This document is kept as the record of the decision
> that was tried.

## Context

ADR 0008 moved the operating system's calls into one backend module and said
plainly what a POSIX process group does NOT keep: a descendant that calls
`setsid()` or `setpgid()` leaves the group, and a group kill is not a
containment mechanism. That was honest, and it left the library with a
promise it could not keep for the case that matters most here - a descendant
that outlives the leader and holds the pipe open.

The package is Linux-only already (ADR 0007), so the contract may be Linux's
contract. And Linux has the mechanism the promise needs: a **cgroup v2**
boundary. A cgroup is inherited by every descendant, and an unprivileged
process cannot leave the cgroup it was placed in - `setsid()` and
`setpgid()` change the session and the process group, and neither of them
moves the process out of its cgroup. The boundary is a property of the
PROCESS, not of the group it belongs to.

The runner was synchronous, with a hand-written `selectors` loop,
hand-written readers, hand-written timers and a hand-written cancellation
flag. That is a second supervision mechanism next to the one
`chatgpt-use` already has, and two mechanisms are two sets of bugs. The
orchestration belongs to a runtime that already does it: Trio owns the
readers, the deadlines, the cancellation and the tasks, and the library keeps
the part nobody else can do - the ownership of the whole invocation tree.

## Decision

### Linux only, and the contract says so

The package supports Linux alone. There is no cross-platform backend, no
backend registry, no plugin discovery and no abstraction for a platform that
does not exist. A second platform gets a second module when there is a
second platform and a test matrix for it.

### Two strategies, and they are named after what they keep

`DirectChild` - the child is started in the caller's session and process
group, exactly as a plain child is. The stop reaches the DIRECT CHILD only,
no group is ever signalled, the descendants are NOT part of the promise, and
they are not killed by accident. The end of the child and its reaping are
bounded by their own budgets.

`OwnedProcessTree` - every invocation gets its OWN ownership boundary, and
the boundary is a cgroup v2 created for that invocation alone. The parent and
every process that belongs to the boundary are the library's to stop. The
exit of the parent does NOT end the invocation; the EOF on stdout and stderr
does NOT end it either. The stop reaches the whole tree, the grace is the
TREE's and does not end when the parent ends, and the survivors are killed
when the grace is over. Processes that belong to another invocation are not
touched, and neither are the processes of the machine.

The names changed with the promises: `DirectChildOnly` is
`DirectChild`, and `OwnedProcessGroup` is `OwnedProcessTree` - because
it is a tree, and a group is not a tree.

### The boundary is a cgroup v2, and there is NO weaker fallback

The boundary is one cgroup v2 directory per invocation, created under the
cgroup this process already belongs to. The parent is placed in it BEFORE it
executes the command, so there is no window in which the user's command runs
outside the boundary. Every descendant inherits it.

If the boundary cannot be created - no unified cgroup v2, no permission, no
delegation, no `cgroup.kill` - the tree strategy REFUSES THE SPAWN and says
why. It does not fall back to `killpg()`: a fallback that keeps the
promise's words and drops its meaning is worse than a refusal, because the
caller cannot see it. The direct-child strategy needs no cgroup and keeps
working without one.

### Trio does the orchestration, the backend does the operating system

Three layers, and each of them says no to the others' work:

- the **Trio runner** owns the asynchronous I/O, the readers, the writer, the
  deadlines, the cancellation, the nursery and the result. There is no
  selector loop, no polling reader, no hand-written timer and no
  hand-written cancellation flag: the deadline is a cancel scope, the readers
  are tasks, and the cancellation is Trio's.
- the **lifecycle** owns the meaning of a stop: the two strategies, the
  graceful escalation, the budgets and the ONE finalization every ending
  goes through.
- the **Linux backend** owns the spawn, the boundary, the signals, the state
  of the boundary and the reaping. It does not run an event loop, and it does
  not read a pipe.

The public API is asynchronous: `result = await run(command, policy)`.
There is no synchronous API kept for compatibility, and the library never
calls `trio.run()`: the CONSUMER owns the runtime. A consumer that needs
the library from another runtime owns a Trio runtime of its own and hands the
work to it - that is the consumer's business, and the library's contract is
that it does not create a runtime behind its callers' backs.

### The spawn is TRIO's, and the PLACEMENT is the parent's

Trio's own `trio.lowlevel.open_process()` starts the child. The child that
it starts is a small LAUNCHER that waits on a gate, and the PARENT puts it
into the boundary before it opens the gate: the launcher executes the
command only after it is inside. So there is no window in which the user's
command runs outside the boundary, and the fork runs no Python code at all.

The placement is NOT a `preexec_fn`. Python's own documentation says that a
callback after the fork is not safe in a threaded application: the child
may have inherited a locked mutex from another thread, and it may hang in
there for ever. A library that is called from a server cannot put that at
the bottom of its spawn. The launcher does a few system calls and nothing
else, in a process that has one thread, and the parent does the placement.

Why not a spawn of the library's own:

- Trio's child watcher is what notices the exit, and it is exact: the
  status is the child's own, taken with a pidfd when the kernel has one.
  A spawn of the library's own would mean a SECOND watcher - and a
  second supervisor of the same child, which is the failure mode this
  package exists to prevent.
- Trio's streams are Trio's streams: the readers are tasks in a nursery,
  and there is no descriptor that a task has to share with a loop.
- The placement is a PUBLIC option of the spawn (`pass_fds`), not a private
  corner of the runtime. The library reaches into nothing.

The one thing the runtime does that the library does not like is worth
saying out loud: CPython's `subprocess` may reap a child that ended on
its own before anybody waited for it. With a process group that was
fatal - a reaped leader's number may be handed to somebody else, and the
group it led with it. With a cgroup it is not: the boundary belongs to
the invocation, and it does not depend on the leader being alive.

### A NUMBER IS NOT AN IDENTITY, and the cgroup does not change that

The members of a boundary are read as NUMBERS, and the kernel says plainly
that a number in `cgroup.procs` may be repeated, including by the reuse of
a number that was freed. A cgroup identifies a SET of processes; it does
not make a number an identity, and reading the list and then signalling by
number can land on a stranger.

So the signals do not use numbers as identities. Every signal is addressed
by a PIDFD - a descriptor that refers to the PROCESS - and the process
behind the descriptor is checked to be inside the boundary before the
signal goes out: its number is read before the descriptor is opened and
again after it, and the two reads must be of the same process or nothing is
signalled.

The FORCE kill is the kernel's own `cgroup.kill`: one write stops the
whole cgroup, and the kernel handles the processes that are on their way
in. When that write FAILS, the cleanup reports the failure and nothing is
done instead - a sweep of the members is a different mechanism with a
different promise, and it is not the same thing. The capability is asked
of the object that is used: the boundary that is created, not the cgroup
of the caller. And it is asked by OPENING the file for writing, not by
looking at its name: a `cgroup.kill` that is there and may not be written
is not a capability, and the write that kills would fail with EACCES at
the moment it is needed. The probe opens the file of a boundary it made
itself and writes nothing, because the write is the kill.

And a kernel that has no `cgroup.kill` at all is NOT given a weaker tree.
The boundary promises that the WHOLE tree is stopped, and a sweep of the
members cannot keep that promise: a process that forks during the sweep may
survive it. So the tree strategy is REFUSED on such a host - Linux 5.14 and
newer - and the direct-child strategy keeps working there, because it
promises nothing about descendants in the first place.

The direct child's own signal goes out by descriptor as well. The
descriptor that refers to it is opened while it is certainly ours - it was
just started and nobody has reaped it - so a number that was freed and
given to somebody else cannot be hit by accident.

And the emptiness of a boundary is asked of `cgroup.events`, and not of the
list of its members: the kernel does not list a process that ended and was
not reaped, so a boundary that holds only a zombie is empty and can be
removed. A boundary that cannot be READ is not an empty one: an unknown
boundary is a cleanup failure, and not a success nobody observed.

The reaping is the runtime's too: `Process.wait()` takes the status, and
the library's own reap budget is what bounds the wait for it.

### The states are separate facts, and the budgets are separate

One flag for "the child is done" was a lie: the parent may have exited
while the tree is still working, the tree may be empty while the pipe is
still held, and the capture may be finished while a reader is still running.
The lifecycle keeps them apart - the parent exited, the parent was reaped,
the boundary is empty, stdout reached EOF, stderr reached EOF, the readers
stopped - and each of them has its own meaning.

The budgets are separate too, and one timeout is not used for all of them:
the execution deadline bounds the command; the graceful termination bounds
the window after SIGTERM; the force termination bounds the wait for the
survivors to be gone; the reap bounds the wait for the parent; the pipe
drain bounds the wait for EOF; the reader shutdown bounds the wait for the
reader tasks; and the boundary cleanup bounds the wait for the empty cgroup.

The DEADLINE ENDS THE WAITING, and it ends it for the direct child as well:
a child that refused the signal is still running, so it is not waited for -
neither for its end nor for the EOF of its pipe - and the answer comes back
at the deadline. A child that took the signal is looked at for a tenth of a
second, through the descriptor that refers to it, and that is all. The
budgets that follow the deadline are bounded on their own, and they are
small: the promise is that nothing the runner does to the child pushes the
answer past that moment.

### ONE finalizer, in ONE order, with the reason kept

Every ending - a normal exit, the deadline, a cancellation, a byte cap, a
failed capture, a failed stdin, an exception on the way out - goes through
the same finalizer, and it is idempotent. For the tree strategy the order is:

1. the primary reason is fixed, and no new operation is accepted;
2. SIGTERM goes to the whole boundary;
3. the WHOLE grace passes, whatever the parent does;
4. the boundary is checked for what is left;
5. the survivors are killed, and the boundary is checked again;
6. the parent is reaped;
7. the pipes are drained within their own budget;
8. the readers and the writer are stopped, and the handles are closed;
9. the empty boundary is removed;
10. the answer carries the PRIMARY reason.

A boundary that is not empty in time is a CLEANUP ERROR, and not a
successful stop. A pipe that fails while the cleanup runs does not replace a
timeout that was already fixed: the reason that broke the run is the reason
that travels.

The cleanup survives the cancellation that caused it, but every stage of it
has its own deadline: a shielded cleanup that can wait for ever is a hang
with a polite name.

The finalization is not FINISHED before it is finished. The flag that says
"this run was settled" is set at the end of the cleanup and not at the
beginning, so a cleanup that stumbled half way through can settle again -
and the stages that did not run yet are exactly the ones that hold the
descriptors, the readers and the boundary. A stage that FAILS does not stop
the stages after it: every stage is guarded, and the failures are COLLECTED
instead of replacing one another. The first failure is the cause the others
follow from - the refusal of a kill is the reason a boundary was left
behind - so it is the one that is reported first, and a later failure never
replaces it.

The same rule is the rule of the caller's own cleanup: `stop_left_running`
answers about the child AND about the boundary of the invocation. A child
that ended does not prove that the boundary is empty - a descendant may be
inside it - so the whole boundary is stopped, leader or no leader, and a
boundary that could not be removed is RAISED and not dressed up as a
success.

The handle is about the INVOCATION, and not about the leader alone. The
leader of a tree may end and choose its exit status while a descendant of
the invocation is still inside the boundary, and that descendant belongs to
nobody now: the caller has to own it, and the handle is how it gets it. So
the outcome says how the leader ended and the handle says what is still
running, and the two are different facts that the result carries together.

## Consequences

- **The package needs a Linux runtime with cgroup v2 for the tree strategy.**
  The requirement is documented - unified cgroup v2 (Linux 5.7), the pidfd
  calls (Linux 5.3), and the kernel's own `cgroup.kill` (Linux 5.14), which
  has to be WRITABLE and not merely there - and the refusal to start without
  them is a feature: a caller that asked for a tree gets a tree, or an error
  that says why there is none.
- **The public API is asynchronous.** `run` is awaited,
  `stop_left_running` is awaited, and the cancellation flag of the old API
  is gone: Trio's cancel scopes are the cancellation, and a caller that has a
  flag of its own bridges it into the runtime it owns.
- **The strategy names change,** and so does the version: a changed public
  API is a MAJOR release, `0.3.0`, and the package is not published yet, so
  no consumer pins the old shape.
- **The consumers are migrated in the same change,** because the old
  implementation is deleted with the new one: two implementations side by
  side is the state this package was created to end.
- **There is no consumer to migrate in THIS repository.** `chatgpt-use` does
  not import the package - it is not a dependency of it (ADR 0007) - and
  `agent-isolation` lives in its own repository, where the migration is that
  repository's change. The async API is therefore landed here on its own, and
  the package stays neutral: it names no consumer and no consumer's
  vocabulary.
- **The contract suite grows real process trees.** The guarantees are proved
  on real subprocesses - a parent that exits and leaves a child, a child
  that calls `setsid()`, a descendant that holds the pipe, a descendant that
  refuses to end - and every scenario checks that nothing was left behind.

## Rejected

- **A process group with the old promise.** It cannot keep a descendant that
  leaves the group, and pretending otherwise is the defect ADR 0008 named.
- **A silent fallback to a process group.** A caller that asked for a tree
  would get a group and no way to tell.
- **A subreaper instead of a cgroup.** A subreaper adopts the ORPHANS of a
  process; it does not stop a descendant that is still running, and it says
  nothing about a process that leaves the group.
- **A cross-platform backend framework.** One platform is one module.
- **An asyncio compatibility layer, `trio-asyncio` or AnyIO.** The consumer
  owns its runtime, and the library does not pretend to be usable from every
  runtime there is.
- **A spawn of the library's own.** A second child watcher is a second
  supervisor of the same child, and the runtime already has one.
- **A `preexec_fn` placement.** Python's own documentation says that a
  callback after the fork is not safe in a threaded application: the child
  may have inherited a locked mutex and hang in there for ever. The gate
  launcher does the same placement with a few system calls and no Python in
  the child.
- **Signalling the members by their numbers.** A number in `cgroup.procs`
  may belong to somebody else by the time the signal goes out, and the
  cgroup does not change that.
- **A sweep of the members instead of `cgroup.kill`.** The sweep is safe
  against a reused number, and it is a different mechanism with a
  different promise: a process that forks while the sweep runs may survive
  it. A host whose kernel cannot stop a cgroup as a whole does not get a
  weaker tree - it gets a refusal.
- **A systemd transient scope instead of a cgroup of our own.** It would
  delegate the boundary to the system manager, and the boundary would then
  be as available as the system manager is: it needs systemd, it needs the
  delegation to be there, and it is not a mechanism every Linux host has.
  The kernel's own cgroup v2 and the pidfd calls are the mechanisms this
  decision uses, and they are the ones the target runtime already has.
- **Keeping the synchronous API.** Two APIs are two contracts, and the old
  one is the one this decision replaces.

## Next

- The consumer migration in `agent-isolation`'s own repository, and the
  removal of the synchronous runner there.
