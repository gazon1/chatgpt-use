# ADR 0008 — the platform backend, the escalation and the one finalization path

- **Status:** accepted
- **Date:** 2026-12-08
- **Issues:** #95 (the ownership backends), #96 (the bounded lifecycle)
- **Builds on:** ADR 0006 (the policy), ADR 0007 (the package)
- **Supersedes:** nothing.

## What ADR 0010 changed here

This ADR is the record of the decision as it was taken, and it is NOT
rewritten: the history stays readable. Eight of its decisions were changed
by **ADR 0010** (the synchronous supervisor, the owned process group, and
no cgroup), and each of them says so where it is written:

- the capability report does not say "whether it stops the descendants"
  any more - the boolean is `signals_process_group`, and it is named after
  what the mechanism DOES and not after what it achieves;
- the termination grace is not a public field of `OwnedProcessGroup` any
  more: it is a stage of the cleanup, and the runner keeps it
  (`process_kit.budgets`). The one window a caller names is the drain grace;
- the questions the backend asks of a leader are three and not two: "has it
  ended, and do we KNOW it?" is not the same question as "is it still our
  child?", and the difference is what a lost ownership looks like.
  **Amended by ADR 0010:** they are FOUR and not three: "somebody else
  REAPED it" and "the QUESTION failed" are different facts, and neither of
  them may be signalled on a guess;
- the group is answered SEPARATELY from the leader: the end of a leader is
  not the end of the group it led, a group that could not be stopped is
  handed back with its leader unreaped, and neither fact is read as the
  other.
- a group kill that SUCCEEDED is not a group that is EMPTY: the signal says
  that it was delivered to at least one member the caller may signal, and
  the group is asked about apart - so a group that still holds a member
  that runs is handed back the same way.
- an EMPTY group is asked about TWICE: the members are read out of `/proc`,
  and the read is a snapshot - a member that forks while the read is made
  leaves a child the read cannot see - so only two looks in a row that find
  nothing running make the group empty. **Amended by ADR 0010:** a HARD STOP
  goes out between the two looks - while the ownership can still be proved -
  and it is what catches the child a look could not see. The look is still a
  look and not a proof, and a process group is not a containment mechanism.
- the group is settled on EVERY ending, and not only on the bad ones.
  **Amended by ADR 0010:** a run that finished on its own may still own a
  member - a descendant that closed the pipes it inherited and went on
  working - and a group that outlives the run is a group nobody owns. So the
  owned group is settled after the capture, whether the capture finished or
  not.
- a handle that the SECOND stop made STALE is dropped: the handle comes back
  when the first attempt to stop the group did not reach it, and the second
  attempt may reach it - then the group is stopped, and a handle about a
  group that is already stopped is not the caller's to stop.
- the answer about the group is ONE OF THREE. **Amended by ADR 0010:** it
  is `EMPTY`, `ALIVE` or `UNKNOWN`, and `UNKNOWN` - a member that
  could not be READ, and so could not be ruled out - is never reported as a
  stopped group: the handle comes back, and the leader stays unreaped.
- the backend and the lifecycle are SEPARATE, and each of them owns one
  thing. **Amended by ADR 0010:** the backend answers the questions about
  the operating system and the lifecycle decides what they mean, so there
  is one implementation of every one of those questions.

## Context

ADR 0007 moved the shared mechanics into `packages/process-kit` and settled
the two strategies, the one thread and the closed outcome vocabulary. Two
things were still open, and both are about the same thing: the code that
touches the operating system.

The runner called the operating system directly - `os.killpg`, `os.kill`,
`waitid(WNOWAIT)` - in the middle of the lifecycle. That is fine for one
platform and wrong for two: the lifecycle is the same everywhere and the
signals are not, and a runner that reaches into the operating system cannot
be pointed at another one without being rewritten.

And the runner said nothing about what its mechanism actually guarantees. A
caller that wants to know whether a descendant that left the group survives
has to read the docstrings, and a docstring is not a report.

The stop was also a single hard kill, and the cleanup was spread over three
helpers: the wait loop stopped the child, the incomplete capture stopped the
group, and the exit status reaped the leader. Three paths, three orders.

## Decision

### The operating system lives in one narrow module

`process_kit.backend` owns everything that is the platform's: the spawn
options a strategy needs, the signals that strategy may send, the way a
group is stopped, and the questions that have to be asked of a leader
without reaping it (`state`, `exited`, `gone`, `ours`). The runner asks
the backend questions and does not call the operating system itself.

**Amended by ADR 0010:** the questions are asked by the LIFECYCLE, which
decides what the answers mean, and the runner asks the lifecycle. The
backend answers, and the runner does not carry a second copy of the
ownership check, the exit check or the group kill.

One module, not a package of them: the package supports Linux alone, and a
second platform is a second module and not a second runner.

### The backend REPORTS what it guarantees

`capabilities(strategy)` returns the mechanism the strategy uses
(`posix_process_group`, `direct_child_signal`), whether it stops the
descendants, and the LIMITS it has - in words, and not as a footnote:

**Amended by ADR 0010:** the boolean is not "whether it stops the
descendants" any more - it is `signals_process_group`, and it is named after
what the mechanism does and not after what it achieves.

- a descendant that leaves the group on its own is not stopped: a group kill
  is not a containment mechanism;
- a successful group kill reaches at least one member of the group, not every
  one of them;
- a member that changed its credentials may be beyond the caller's rights,
  and the signal does not take;
- the direct-child strategy signals one process, is not waited for after the
  deadline, and hands a child it could not signal back to the caller.

**Amended by ADR 0010:** a group that still holds a member that RUNS is
handed back to the caller, with its leader unreaped. The group kill says
that the signal was delivered - to at least one member the caller may
signal - and not that every member took it, so the group is asked about
apart, after the leader is gone. A member this process may not SEE - another
user, on a host with `hidepid` - cannot be found at all. **Amended by ADR
0010:** that is not a limit of the report but a third ANSWER: the group is
`UNKNOWN` - a member that could not be read is a member that could not be
ruled out - and `UNKNOWN` is never reported as a stopped group, so the
handle comes back and the leader stays unreaped.

A report that only says what the mechanism DOES would be an advertisement.
The limits are the point of it.

### The owned group is asked to end before it is killed

The stop is a bounded graceful escalation: SIGTERM to the owned group, the
`terminate_grace`, then SIGKILL for the survivors. A child that can shut
itself down cleanly is allowed to; one that cannot is killed, and the grace
is over either way. A grace of zero is the hard stop the caller asked for.

**Amended by ADR 0010:** the grace is not a public field of the strategy any
more. It is a stage of the cleanup, and the runner keeps it.

THE GRACE IS THE GROUP'S, NOT THE LEADER'S. The whole window passes,
whatever the leader does. A leader that ends the moment it is asked leaves
a descendant that is shutting itself down cleanly, and the descendant is
what the grace is for: a wait that ended with the leader would be a wait the
descendant never had. The same is true of a leader that had already exited
on its own and left a descendant holding the pipe - the case this library
cares about most.

The grace is a DELAY, and a delay is where a recycled number comes from: a
leader that somebody else reaped in the meantime has a pid that may be
somebody else's now, and the group it led may be another group's. So the
ownership is PROVED AGAIN before the kill, exactly as it is proved before the
first signal, and a leader we cannot ask about is left alone. A late kill
must never land on a stranger.

The leader is NOT reaped to make the wait shorter: an unreaped leader keeps
its number, and that is what the second ownership proof rests on.

The direct-child strategy does NOT escalate: its promise is that the
deadline ends the waiting, and a grace would be a second the caller never
asked for. It signals the direct child, best effort, and never waits.

### ONE finalization path

A normal exit, a timeout, a cancellation, a byte cap that reached the child,
a pipe that failed under the reader, a capture that never finished and a
CONTEXT EXIT - an exception on the way out - all end in the same place, and
they end in the same order:

1. the child is stopped the way the strategy promised - and a child that
   refused the signal is handed back, not lost. **Amended by ADR 0010:** a
   GROUP that could not be stopped is handed back too - with its leader
   unreaped, because the number of that leader is what the group is
   identified by - and the end of the leader is never read as the end of the
   group. A group kill that SUCCEEDED is not a stopped group either: a group
   that still holds a member that runs is handed back the same way;
2. the group is given its BOUNDED TERMINATION PERIOD - the whole window,
   whatever the leader does;
3. the pipes are given their bounded window - the drain grace for a run that
   finished on its own, nothing for a run that was stopped;
4. the group that outlived the child is settled - and the second contact is
   the HARD STOP, because the first one already spent the grace.
   **Amended by ADR 0010:** the group is settled whether the capture
   finished or not - a descendant that closed the pipes it inherited and
   went on working belongs to this invocation too;
5. the leader is reaped LAST, while its number, and the group it leads, are
   still ours.

The stops are idempotent: a stop that finds nothing to stop is not a
failure, so the path that settles the group twice - the deadline and then the
capture that did not finish - is the same path twice and not a race.
**Amended by ADR 0010:** the successful exit settles the group once, and it
settles it the same way.

A CONTEXT EXIT IS ONE OF THE ENDINGS, not a way around them. The exception
that broke the run is the one that travels to the caller, and the cleanup on
the way out is the same cleanup, in the same order, with the same ownership
proofs - so a run that blew up leaves no more behind than a run that
finished. A failure of the cleanup is reported BESIDE the error and never
over it, and a child that refused the signal is handed back with the error
instead of being lost behind it.

## Consequences

- **The public API grows.** `capabilities` and `Capabilities` are new, and
  `OwnedProcessGroup` takes a new field, `terminate_grace`. That is a MINOR
  release: `0.2.0`. The package is not published yet, so no consumer pins
  the old shape. **Amended by ADR 0010:** the termination grace is no longer
  a public field - it is a stage of the cleanup, and the runner keeps it
  (`process_kit.budgets`). The one window a caller names is the drain grace.
- **The strategies keep their names.** `OwnedProcessGroup` and
  `DirectChildOnly` are the two strategies #83 settled, and they are still
  the two strategies: the owned process group and the direct child. The
  issues that asked for them call them the owned process TREE and the DIRECT
  CHILD, and the report says plainly what the tree is: a process group, not
  a containment mechanism.
- **The contract suite proves the new behaviour on real processes.** A child
  that traps SIGTERM records that it was asked and keeps running: only the
  escalation stops it, and the escalation is bounded. The direct-child
  strategy is shown to signal one process and never a group. The grace is
  proved on a real TREE: a leader that ends the moment it is asked, and a
  descendant that is still working - the descendant keeps working through the
  window, and a descendant that refuses to end is killed after it and not
  before. The finalization is recorded at the backend boundary - the
  ownership checks, the signals and the reaping - and not in a mock of the
  runner's own helper.

## Rejected

- **A second implementation to compare against** - the fixtures and the
  contract suite are the comparison, and a Rust or C reference would be a
  second thing to keep in step.
- **cgroups, a subreaper or a process reaper** - they are different
  mechanisms with different guarantees, and this one is a process group. The
  report says so instead of pretending otherwise.
- **A graceful escalation for the direct child** - it would add a wait the
  strategy explicitly does not promise.
- **A callback for the cleanup** - the cleanup is not the consumer's, and a
  callback would make the finalization order somebody else's business.

## Next

- #85 — wire `chatgpt-use`'s call sites to the library, and keep every
  current diagnostic. The escalation is a behaviour change the consumer may
  want to tune (`terminate_grace=0.0` is the old hard kill).
- #86, the rest of it — the registry the package is published to, and the
  repository it is bootstrapped in.
