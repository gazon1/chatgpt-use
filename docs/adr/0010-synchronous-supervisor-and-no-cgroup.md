# ADR 0010 — the synchronous supervisor, the owned process group, and no cgroup

- **Status:** accepted
- **Date:** 2026-12-08
- **Issues:** #95 (the ownership backends), #96 (the bounded lifecycle)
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

### The ownership boundary is a POSIX PROCESS GROUP, and nothing more

`OwnedProcessGroup` starts the child in a FRESH session, so it leads a group
of its own, and the group is stopped with `killpg`. `DirectChildOnly` starts
the child as any plain child and signals the child alone; it never calls
`killpg` at all.

There is no cgroup, no namespace and no libcontainer implementation. The
boundary of an invocation is the group it created, and the group is
identified by the leader's own pid.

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

### There is ONE lifecycle, and no second layer of it

The stop of a child is the runner's own finalization path, and the backend
answers the questions about the operating system. A separate
`stop_tree()` - a second way to end an invocation, with its own order and
its own budgets - is not ported: two lifecycle layers are two sets of bugs
and two answers to the same question.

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

### The capability report is TRUTHFUL

`capabilities(strategy)` says what the backend on this host DOES and what it
cannot do. It reports a mechanism it has actually used, and it does not
advertise a boundary it does not keep: the mechanism is
`posix_process_group`, the descendants are stopped only while they stay in
the group, and the limits are in words rather than in a footnote.

## Consequences

- **The package is synchronous and dependency-free again.** The Trio
  dependency, the `pytest-trio` plugin and the asynchronous API are gone,
  and the runtime dependency list of the package is EMPTY - which is what
  `pgroups` issue #4 asks for and what the wheel smoke test proves.
- **The strategies keep the names they had.** `OwnedProcessGroup` and
  `DirectChildOnly` are the two strategies of ADR 0008, and they are the two
  strategies of `pgroups` issue #2. The version stays `0.2.0`: the public
  API of the package is not changed by this decision, and the package is not
  published yet, so no consumer pins the old shape.
- **The package stays in THIS repository for now.** Moving it to
  `gazon1/pgroups` is that repository's issue #4, and it happens when the
  name and the owner are confirmed. Until then it is developed, gated and
  built here.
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

## Next

- The move to `gazon1/pgroups` (`pgroups` issue #4), and the consumer
  migrations that follow it.
