# process-kit

The async process primitives that `chatgpt-use` and `agent-isolation` have
in common: what to run, how to supervise it, and how to say how it ended.

The package is deliberately small and deliberately neutral. It knows how to
start a child process, how to keep it inside a deadline, how to bound its
output, how to stop it, how to own the WHOLE TREE it belongs to, and how to
report the result. It knows nothing about shells, permission modes,
sandboxes, browsers or the applications that use it.

- **Runtime dependencies:** `trio`. Nothing else at runtime.
- **Supported range:** Python 3.12 on Linux - the intersection of what both
  consumers actually need and what this package's own CI tests.
- **Version:** `0.3.0`. The version is immutable: a consumer pins a released
  version, and a release never depends on a moving branch.

## The public API

```python
import trio

from process_kit import CommandSpec, OwnedProcessTree, ProcessPolicy, StreamMode, run


async def main() -> None:
    result = await run(
        CommandSpec("git", ("diff", "--stat")),
        ProcessPolicy(
            strategy=OwnedProcessTree(drain_grace=2.0),
            timeout=30.0,
            streams=StreamMode.CAPTURED,
            stdout_cap=1_000_000,
        ),
    )

    if result.complete:
        print(result.stdout.decode("utf-8", errors="replace"))


trio.run(main)
```

The CALLER owns the Trio runtime. `run` is a coroutine: it is awaited
inside the caller's own `trio.run`, and it never starts a runtime of its
own. There is no `asyncio` adapter and no `AnyIO`: this package is a Trio
library, and a consumer that wants a different runtime does not use it.

Seven things, and nothing else:

| Value | What it is |
|---|---|
| `CommandSpec` | the identity of a command: argv, cwd, environment, passed descriptors |
| `ProcessPolicy` | how to supervise it: deadline, streams, byte caps, termination strategy |
| `run` | the one entry point that starts the child and owns its lifecycle |
| `RawResult` | what the run produced: bytes, a return code, one typed outcome |
| `stop_left_running` | how a caller ends a child that refused the signal and was handed back |
| `left_running_of` | how a caller gets the child a failed run could not stop |
| `capabilities` | what the platform backend does on this host, and what it cannot do |

`LeftRunning` is the handle the result carries when the child refused the
signal: the child itself - the process the runner started, not a number that
names it - and the ownership boundary it belongs to, if the invocation had
one.

## The rules

### The library owns the child

`run` creates the process and owns its whole lifecycle: the streams, the
deadline, the cancellation, the byte caps and the cleanup. There is no second
entry point that waits on a child somebody else started, because two owners of
one child is the failure mode this package exists to prevent: the one that
starts it and the one that cleans it up can disagree about the deadline, the
caps or the strategy, and the disagreement shows up as a hang. The one
exception is a child the runner could not stop: the ownership moves to the
caller EXPLICITLY, in the result, and the caller ends it.

### Trio owns the orchestration

The runner is a Trio nursery with one task per concern: the exit watcher, the
cancel watcher, the stdin writer, and one reader per captured stream. There
is no selector loop, no polling of the pipes, no hand-written timer and no
manual propagation of cancellation: the deadline is `trio.move_on_after`, the
cleanup is a shielded `trio.CancelScope`, and the readers are Trio streams
read concurrently by tasks that Trio waits for.

When `run` returns, no task of the package is still alive: the nursery has
joined every one of them, and every pipe is closed.

### The child is owned from the moment it starts

Every way out of the runner ends with the child stopped the way the
strategy promised and the descriptors closed: the deadline, the cancel
flag, the byte cap, a pipe that failed under the reader, and an exception.
An exception is PASSED ON to the caller, never swallowed into a result - a
child left running behind an exception is a process nobody owns any more.

### A child that refused the signal is handed back, not lost

The runner stops the child the way the strategy promised, and sometimes the
signal does not take: a child that changed its uid - a `sudo` that became
root - refuses the signal of the user that started it. The deadline ended
the waiting, so the runner may not wait for it either.

A live child nobody holds is a process nobody can stop. So the result
carries it: `RawResult.left_running` is a `LeftRunning` - the child itself,
and the boundary it belongs to - and the caller owns the child until it
stops it with `stop_left_running`.

The handle holds the PROCESS, not a number that names it. A pid is not an
identity: the operating system hands it to somebody else as soon as the
process is gone, and a handle that carried only a number could stop a
stranger's process. So the handle keeps the process AND the descriptor
that refers to it: the signal goes out through the descriptor, and the
process behind it is the one the runner started, whatever happened to its
number since.

**THE HANDLE IS ABOUT THE INVOCATION, AND NOT ABOUT THE LEADER ALONE.** A
leader that ended is not the end of the tree it started: a descendant may
still be inside the boundary, and a descendant that is still inside is a
process that belongs to nobody now. So a tree that is not over is handed
back even when its leader ended and chose its exit status - the handle
carries the boundary, and the boundary is what stops it. The two facts are
different and the result carries both: the outcome says how the leader
ended, and the handle says what is still running.

An EXCEPTION does not lose the child either. A run that breaks somewhere in
the supervisor still owns the child it started, and the cleanup stops it the
way the strategy promised. The error that propagates is the one that broke
the run - a `KeyboardInterrupt` stays a `KeyboardInterrupt` - and it is
never replaced by a result. A child that REFUSED the signal travels WITH
the error: `left_running_of(error)` is the handle, and the caller owns the
child from then on. A cleanup that failed itself is reported beside the
original error (`cleanup_error`), never over it. And a cleanup can fail in
more than one place: `cleanup_error` is the FIRST of the failures - the
cause the others follow from - and `cleanup_errors` is all of them, in the
order they happened. A later failure never replaces the first one: the
refusal of a kill is the reason a boundary was left behind, and a report
that only said "the boundary is still there" would have lost the reason.

### The output is bytes

`RawResult.stdout` and `.stderr` are the bytes the child wrote. The package
never decodes them: a consumer decodes with its OWN error policy. That is why
`chatgpt-use` replaces undecodable bytes while `agent-isolation` keeps them
with `surrogateescape` - a library that decoded would pick one consumer's
policy for the other, and a path byte that is not valid UTF-8 must not be
dropped on the way to a snapshot.

### The cap is in bytes, and it is applied while reading

`stdout_cap` and `stderr_cap` are limits in BYTES, counted on the wire. `None`
means NO cap. The cap is applied while the pipe is read: a child that writes
more than the cap is not blocked on a full pipe - the reader keeps draining
and keeps what fits - so the memory a run costs is the cap and not the output.
A cap on an inherited stream is refused: nothing is captured, so there is
nothing to cap. A cap that is reached starts the ONE stop path, exactly like
the deadline and the cancel flag do.

### The timeout is a deadline in seconds

`timeout` is a FINITE POSITIVE number of seconds, or `None` for no deadline.
Zero is not a deadline - it is a run that must end before it starts - so it is
refused, and so are NaN, infinity and booleans. A consumer whose own callers
pass a legacy zero (`chatgpt-use`'s `--bash-timeout 0` means "unlimited")
translates it at its own boundary, before a policy is built: the library stays
strict and the consumer keeps its own meaning.

The deadline ENDS THE WAITING. The child is stopped when it can be, and the
answer comes back on time whether or not the signal was refused.

Nothing the runner does to the CHILD may push the answer past the deadline.
The budgets are SEPARATE and each one is bounded on its own:

| Budget | What it bounds |
|---|---|
| the execution deadline | how long the command may run |
| the terminate grace | how long the tree may take to end after SIGTERM |
| the force wait | how long the survivors may take to leave the process table after SIGKILL |
| the reap | how long the parent may take to be reaped |
| the drain grace | how long the pipe readers may wait for an EOF a descendant holds open |
| the boundary cleanup | how long an empty boundary may take to be removed |
| the direct child's look | how long a stopped direct child is looked at (a tenth of a second) |

One timeout is NOT used for all of them. A run that used up its budget gets
no second window of its own: the tree was already asked to end and already
waited, so what follows is the hard stop.

THE DEADLINE IS CHECKED BEFORE AN EXIT IS ACCEPTED. A run that used up its
budget is not a run that finished inside it, even when the runner notices the
exit in the same breath: the runner cannot know when the child actually
finished, so it reports the budget - and a run that reports the budget
carries no exit status, because the child never chose one.

The cancel flag names ONE run, and it wins over the deadline: when the flag
and the budget arrive together, the flag is the answer. The flag is the
caller's own instruction about this call; the deadline is a general budget.
The flag is checked FIRST of all, so a run whose flag was set is a cancelled
run even when the child happened to be finishing at the same moment - and a
cancelled run carries no exit status either, because the runner does not
claim an exit status for a run the caller ended.

### The environment has three states

`env=None` inherits the caller's environment, `env={}` is intentionally
empty, and an explicit mapping is that mapping. The two empty ones are never
collapsed: an empty environment is a choice and inheritance is another one.
The package never mutates `os.environ`.

### Capture completeness has one definition

| Word | Meaning |
|---|---|
| `complete` | the captured bytes are the WHOLE output |
| `partial` | the captured bytes are a PREFIX of the output, for any reason |
| `truncated` | the BYTE CAP is why |
| `stopped` | WE stopped the child - the deadline, the flag, or a cap that reached it while it was still running. A child that REFUSED the signal stopped nothing, and the result says so in `left_running` |

A spawn failure has no output at all, so it is neither complete nor partial.
A capture that FAILED - a pipe that could not be read - is partial and is
not a truncation: no limit was reached, so no limit is what shortened it.

A cap the child reached ON ITS OWN - it wrote more than the cap and finished
a moment later - stopped nothing, so the run is not stopped even though the
output is a prefix. The return code is what says which of the two happened:
no return code means we stopped the child.

## The outcomes

The set is closed, and each end is its own type:

| Outcome | What happened | Return code |
|---|---|---|
| `Exited` | the child ran to its own end | the child's own, zero or not |
| `TimedOut` | the deadline stopped it - or it refused the signal and was handed back | none - it never chose one |
| `Cancelled` | the caller's flag stopped it - or it refused the signal and was handed back | none |
| `Capped` | the byte cap stopped it, or its output hit the cap | the child's own if it finished on its own, none if the cap stopped it |
| `CaptureFailed` | the pipe failed under the reader, so the capture is a prefix | the child's own if it had already finished, none if the failure stopped it |
| `IncompleteCapture` | the child finished, but the capture did not: the pipe never reached EOF, usually because a descendant held it open | the child's own |
| `SpawnFailed` | it never started | none |

### The result refuses the combinations it does not allow

`RawResult` validates itself: an exited run always carries the child's own
exit status, a run we stopped never carries one, a spawn failure carries
neither an exit status nor any output, and the captured output is bytes. A
value that could not come out of a run is refused where it is built, and not
in every consumer that reads it.

A spawn failure is NOT a non-zero exit, and it says why: `SpawnFailureKind`
separates a missing executable (a name that does not exist) from a permission
failure (a command that exists and cannot be run) from any other operating
system refusal, and carries the `errno` and the message. A tree strategy
whose ownership boundary cannot be created is a `SpawnFailed` too: the
command does not run at all, because it cannot run with the promise the
caller asked for. So is a launcher that was never released - the gate that
holds the command closed could not be opened, and the command never ran:
the exit status of a launcher is not the exit status of the command, and a
spawn that reports one as the other is a lie the caller cannot see
through. A spawn that fails leaves NOTHING behind: the boundary is removed
again, the descriptors are closed and the child is ended, whether the
failure was the boundary, a pipe that could not be made, or the gate.

An `Exited` run is the LEADER's own end, and the tree may still be alive:
the outcome says how the leader ended, and `left_running` says what is
still running. A run that carries no handle leaves nothing of the
invocation behind.

## The two strategies

The strategy says how the child is started AND how it is stopped, because
the two cannot be chosen apart: a tree can only be stopped if the invocation
created the boundary that holds it, and a child that was put in a boundary
must be put there on purpose. There is no default, and there is no third
strategy and no callback.

| Strategy | How the child is started | What it stops |
|---|---|---|
| `OwnedProcessTree(drain_grace=..., terminate_grace=...)` | in a cgroup v2 boundary created for this invocation ALONE | every process inside that boundary |
| `DirectChild()` | in the CALLER'S session and process group, as any plain child | the direct child, best effort; no group and no boundary is ever signalled |

### `OwnedProcessTree`: the boundary is a cgroup v2

A process GROUP is not enough for the promise. A descendant can leave a
group - `setsid()` and `setpgid()` are ordinary calls - and a group that no
longer holds the tree cannot end it. A cgroup is a property of the PROCESS:
every descendant inherits it, and neither of those calls moves a process out
of it. So the tree strategy owns a cgroup, and not a group.

The boundary is created BEFORE the child is started, and the child is put
into it by the PARENT before it executes the command. The child starts as a
small LAUNCHER that waits on a gate; the parent moves it into the boundary
and only then opens the gate, and the launcher executes the command. There
is no window, not even a short one, in which the command runs outside the
boundary, and every descendant the command creates inherits it. The launcher
runs no Python code between the fork and the exec: a callback there would
run in a child that inherited the state of every other thread, and a mutex
that was locked at that moment would never be unlocked.

What it guarantees: the processes that are inside the boundary when the
stop arrives are asked to END, and the ones that are still there when the
grace is over are KILLED - as far as the caller's rights allow.

What it does NOT promise: a member that changed its credentials - a `sudo`
that became root - may be beyond the caller's rights, and a process that a
privileged helper moved into another cgroup has left the boundary.

THE PARENT'S EXIT IS NOT THE TREE'S END. The parent may exit on its own, or
the moment it is asked, while a descendant is still working - and that
descendant is what the tree owns. The grace is the TREE'S, not the parent's:
the whole window passes whatever the parent does, because a descendant that
is shutting itself down cleanly is what the grace is for. The same is true of
the pipes: EOF on stdout or stderr is not the end of the invocation either, so
a descendant that holds the pipe open is bounded by the drain grace and not
by the parent's exit.

The stop happens in this order:

1. every member of the boundary is asked to end with SIGTERM;
2. the whole terminate grace passes - regardless of the parent's exit;
3. what is still inside is killed with SIGKILL, through the kernel's own
   `cgroup.kill` - the one write that stops the whole cgroup, and the
   one that does not miss a process that is on its way in;
4. the boundary is waited for to be empty, and removed only when it is.

The grace is not one look: the boundary is read again and again while the
window passes, so a descendant that is forked while the tree is being
stopped is asked to end as well.

**A NUMBER IS NOT AN IDENTITY.** The members of a boundary are read as
numbers, and a number that was read a moment ago may belong to somebody
else by the time the signal goes out. So every signal is addressed by a
PIDFD - a descriptor that refers to the PROCESS and not to its number - and
the process behind the descriptor is checked to be inside the boundary
before the signal is sent. The direct child's signal goes out the same
way: the descriptor is opened while the child is certainly ours, and the
signal cannot land on whoever was given its number later.

**THE FORCE KILL IS THE KERNEL'S, AND NOTHING ELSE.** The survivors are
killed by the kernel's own `cgroup.kill`, because one write stops the
whole cgroup and does not miss a process that is on its way in. A sweep of
the members, one process at a time, is NOT that: it is safe against a
reused number and it is a different mechanism with a different promise,
and a process that forks during the sweep may survive it. So when that
write FAILS the cleanup reports the failure and does nothing instead, and
a host whose kernel has no `cgroup.kill` at all is NOT given a weaker
tree: the tree strategy is refused there.

A grace of zero is the HARD STOP the caller asked for: the tree is killed and
never asked. A boundary that is not empty in time is a CLEANUP ERROR and not
a tree that was stopped: the kernel refuses to take a cgroup away from the
processes inside it, and the result reports it beside the outcome.

### `DirectChild`: one process, and nothing else

The child inherits the caller's session and process group, exactly as a plain
child does. This strategy never takes a new session, never creates a
boundary, and never signals a group or a cgroup: a boundary it did not ask
for is a promise it does not make. `killpg` is NEVER called.

The signal goes to the DIRECT CHILD only, and when the signal does not take,
the WAITING still ends at the deadline: nothing after it may push the answer
past that moment. A descendant is NOT stopped by this strategy - that is the
promise of that strategy, and not an oversight - and a descendant that holds
the pipe open keeps it open.

**THE ANSWER COMES BACK AT THE DEADLINE, AND THE WAITING IS NOT ONE.** A
direct child that REFUSED the signal is still running, so it is not waited
for at all: not for its end, and not for the EOF of its pipe. A child that
TOOK the signal is LOOKED AT - the descriptor that refers to it says whether
it is gone, and the window it is given is a tenth of a second - and that is
all: the pipe of a child that is gone is read for a moment longer, and the
pipe of a child that is still running is not read at all. The whole of what
follows the deadline is a tenth of a second and a twentieth, and both of them
are bounded on their own.

The signal goes out by DESCRIPTOR: the descriptor that refers to the child
is opened while the child is certainly ours, so a number that was freed and
given to somebody else cannot be hit by accident. No group is signalled, and
no number is ever used as an identity.

## The Linux runtime requirements

The tree strategy needs a Linux host with a **writable unified cgroup v2
hierarchy**. Concretely:

- cgroup v2 must be mounted (`cgroup2` in `/proc/self/mountinfo`);
- the cgroup this process belongs to must be writable by this user, so that
  a boundary can be created inside it;
- `cgroup.procs` must be writable in that boundary, so the parent can put
  the child into it;
- `cgroup.kill` (Linux 5.14 and newer) must be there AND it must be
  WRITABLE: it is what stops the whole boundary in one write, and a host
  without it is NOT given a weaker tree. A file that is there and may not
  be written is not a capability: the check opens the file of a boundary it
  made itself and writes nothing, because the write is the kill. A host
  whose kill cannot be opened for writing is refused here too, and it says
  why - the same refusal, and not a weaker promise.

The mount that is used is the one that EXPOSES the cgroup of this process,
and the most specific of those: a host may mount the unified hierarchy more
than once - a bind of a subtree next to the whole thing, a namespace that
shows a part of it - and the first mount in the table is not necessarily the
one this process belongs to.

The signals themselves need `pidfd_open` and `pidfd_send_signal`
(Linux 5.3 and newer): a descriptor that refers to the PROCESS and not to
its number is what every signal goes out through. The versions, in one
place:

| Mechanism | Linux | What it is for |
|---|---|---|
| unified cgroup v2 | 5.7 | the ownership boundary itself |
| `pidfd_open`, `pidfd_send_signal` | 5.3 | addressing a process instead of a number |
| `cgroup.kill` | 5.14 | stopping the whole boundary in one write |

The emptiness of a boundary is asked of the kernel's own `cgroup.events`,
and not of the list of its members: the kernel does not list a process that
ended and was not reaped, so a boundary that holds only a zombie is empty,
and it can be removed. A boundary that cannot be READ is not an empty one:
an unknown boundary is a cleanup failure and not a success.

**THERE IS NO FALLBACK.** When the boundary cannot be created, the spawn is
REFUSED and the command does not run. A weaker mechanism wearing the
promise's words - a `killpg` in place of a cgroup - is worse than a refusal
the caller can see, because the caller cannot see it. `DirectChild` needs no
cgroup and keeps working without one.

`capabilities(strategy)` says what the backend on THIS host does, and what it
cannot do:

```python
from process_kit import OwnedProcessTree, capabilities

report = capabilities(OwnedProcessTree())
print(report.mechanism)  # 'cgroup_v2_ownership_boundary'
print(report.stops_descendants)  # True
print(report.limits)  # what the mechanism does NOT keep
```

The report is per strategy, because the strategy is what picks the
mechanism, and the limits are part of it and not a footnote.

## The backend

Everything that is the operating system's lives in one module,
`process_kit.backend`: the ownership boundary, the spawn that puts the child
inside it, the signals the strategy may send, the questions that have to be
asked of the boundary, the reap and the removal of the boundary at the end.
The runner asks that module questions and does not call the operating system
itself.

The package supports LINUX ALONE. There is no registry of backends, no
plugin discovery and no second platform waiting to be implemented: a second
platform would be a second module, and until there is one this module is one
module.

## One finalization path

A normal exit, a timeout, a cancellation, a byte cap that reached the child,
a pipe that failed under the reader, a capture that never finished and a
CONTEXT EXIT - an exception on the way out - all end in the SAME place, and
they end in the same order: the tree is stopped the way the strategy
promised, the pipes are given their bounded window, the parent is reaped,
the remaining output is drained, and the boundary is removed.

The finalizer is IDEMPOTENT: a stop that finds nothing to stop is not a
failure, and the path that settles the tree twice is the same path twice and
not a race.

It is also SHIELDED, but only for a bounded time: an outside cancellation
does not abandon a live child, and every stage of the cleanup has its own
deadline, so the shield cannot hang for ever.

**A STAGE THAT FAILS DOES NOT STOP THE ONES AFTER IT.** The stages are the
tree is stopped, the parent is reaped, the output is drained, the readers
are closed and the boundary is removed - and the ones that come after a
failed one are exactly the ones that release the descriptors, the readers
and the boundary. So every stage is guarded, every failure is kept, and a
cleanup that stumbled half way through still finishes the rest. A run that
is settled is settled at the END of it: a run whose cleanup did not finish
is not a run that is done, and the second attempt finds the stages that did
not run yet.

**THE FAILURES ARE COLLECTED, NOT REPLACED.** The first failure is the
cause the others follow from, so `cleanup_error` is that one, and
`cleanup_errors` is every one of them. The refusal of a kill and the
boundary that could not be removed are two facts about the same cleanup,
and the second one does not make the first one disappear.

`stop_left_running` answers about BOTH facts as well: the child is gone, and
the boundary of the invocation is removed. A child that ended does not prove
that the boundary is empty - a descendant may be inside it - so the tree is
stopped as a whole, leader or no leader, and a boundary that could not be
removed is RAISED and not dressed up as a success. A cleanup that failed
silently is the thing this library is against.

A context exit is one of the endings and not a way around them: the error
that broke the run is the one that travels to the caller, and a failure of
the cleanup is reported beside it and never over it. A child that refused
the signal is not lost behind the error - the handle travels with it, and
the caller owns the child from then on.

## How the two consumers map the outcome

The mapping is the CONSUMER's, and it is the consumer's own contract. It is
recorded here so the two are not confused with each other.

`chatgpt-use` keeps its own vocabulary (`End`: `exited`, `timed_out`,
`cancelled`, `capped`, `pipe_held`) and its own port (`ProcessOutcome`, with
`end` as a string and `missing` as a flag). Its bounded capture decodes the
bytes with `errors="replace"`.

`agent-isolation` keeps its own result (`Result(rc, out, err)`) and its own
mapping:

| Outcome | `agent-isolation` | `chatgpt-use` |
|---|---|---|
| `Exited` | the child's own return code | `exited` |
| `TimedOut` | 124, with the timeout diagnostic and NO captured output | `timed_out` |
| `Cancelled` | the caller's own contract | `cancelled` |
| `Capped` | the caller's own contract | `capped` |
| `IncompleteCapture` | the caller's own contract | `pipe_held` |
| `CaptureFailed` | the caller's own contract | the caller's own contract |
| `SpawnFailed`, missing | 127, `command not found` | `missing=True` |
| `SpawnFailed`, other | 126, the operating system's reason | `missing=True` |

A timeout in `agent-isolation` returns NO captured output today, and the
library's partial bytes must not turn that into one: the consumer maps the
outcome, and it keeps its own promise.

## Development

While the package lives in the `chatgpt-use` repository, its development
environment is that repository's: the pinned tools and the locked
dependencies come from the root `pyproject.toml` and `uv.lock`, and the
contract suite runs with the repository gate (`mise run check`). The package
is deliberately NOT a dependency of `chatgpt-use`: it is not published, and
a published wheel must not depend on an unpublished one.

The package gets its own repository, its own lock and its own CI matrix when
its name and its owner are confirmed; until then it is developed, gated and
built here, and the wheel smoke test proves that it works without this
repository.

## Licence

MIT - the same licence, and the same copyright holder, as the repository this
package lives in: `Copyright (c) 2026 leeguooooo`. The package is developed
inside that repository, so it carries its licence unchanged (see `LICENSE`),
and the repository's own test keeps the two from drifting apart.

The standalone repository has an owner of its own, and the holder changes
with it: until that owner is confirmed, the licence and the holder are the
repository's.
