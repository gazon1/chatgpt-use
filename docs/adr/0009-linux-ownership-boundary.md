# ADR 0009 — the Linux ownership boundary, and the async supervisor

- **Status:** accepted
- **Date:** 2026-12-08
- **Builds on:** ADR 0006 (the policy), ADR 0007 (the package), ADR 0008 (the backend)
- **Supersedes:** the "cgroups, a subreaper or a process reaper" paragraph of
  ADR 0008's *Rejected*, and ADR 0008's "the strategies keep their names".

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
delegation - the tree strategy REFUSES THE SPAWN and says why. It does not
fall back to `killpg()`: a fallback that keeps the promise's words and drops
its meaning is worse than a refusal, because the caller cannot see it. The
direct-child strategy needs no cgroup and keeps working without one.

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

## Consequences

- **The package needs a Linux runtime with cgroup v2 for the tree strategy.**
  The requirement is documented, and the refusal to start without the
  boundary is a feature: a caller that asked for a tree gets a tree, or an
  error that says why there is none.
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
- **Keeping the synchronous API.** Two APIs are two contracts, and the old
  one is the one this decision replaces.

## Next

- The cgroup v2 spike and the capability checks: what the target runtime
  actually provides, and what the library says when it does not.
- The spawn decision: Trio's own spawn with a placement handshake, or a
  spawn of the library's own.
- The consumer migration, and the deletion of the synchronous runner.
