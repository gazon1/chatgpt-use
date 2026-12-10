# ADR 0007 — the shared process library: the package, its version and its suite

- **Status:** accepted
- **Date:** 2026-12-07
- **Issues:** #84 (the typed result), #86 (the package)
- **Builds on:** ADR 0006 (the command identity and the supervision policy)
- **Supersedes:** nothing.
- **Amended by:** ADR 0011 - in ONE decision only: where the package lives.
  It moved to `gazon1/pgroups`, which is the repository that owns it. Every
  other decision below stands as it was written.

## Context

ADR 0006 settled the two neutral values the shared library is built on —
what a command IS (#82) and how a run is supervised (#83) — and left the
result vocabulary (#84) and the package itself (#86) open. Both were behind
a go/no-go gate: a package that only carries argv, cwd and env is a handful
of lines that do not deserve their own repository, and the gate is allowed to
say "no".

## The gate: GO, and why

The shared surface is NOT data plumbing. Both consumers have to answer the
same five questions about a child process, and both answer them today:

| Question | chatgpt-use | agent-isolation |
|---|---|---|
| how is the child stopped | a fresh session, then `killpg` | the direct child, best effort, never a group |
| what happens at the deadline | the wait ends, the group dies | the wait ends, the pipes are closed, the child may live |
| what happens to the output | capped at the byte level, drained on threads | uncapped, read to the end |
| what is a missing command | `FileNotFoundError` | 127 |
| what is a command that cannot be run | `OSError` | 126 |

Those are MECHANICS: a lifecycle, a cleanup, a bound. Two copies of them is
where the bugs were found before (an unbounded `join()` in the shell, a
cap applied after the fact in three places, a pid mistaken for an identity).
The plumbing — argv, cwd, env — is the small part of it, and it is already
`CommandSpec`.

The gate also asks whether the package REDUCES duplication. It does, once
the call sites are wired to it (#85): the bounded capture, the wait loop, the
kill and the spawn-failure classification exist once instead of twice, and
the two consumers keep their own policy on top. The library owns no
consumer's semantics: the shell's permission mode, the git environment
scrub, agent-isolation's sanitized environment and its 124/127/126 mapping
stay where they are.

## Decision

### The package lives in this repository, as its own project

(Amended by ADR 0011: the package lives in `gazon1/pgroups` now, and this
repository keeps the contract. The paragraph below is the decision as it
was taken, and it is kept as the record of it.)

`packages/process-kit/` is a standalone Python project: its own
`pyproject.toml`, its own `README.md` (the API documentation), its own
`CHANGELOG.md` (the version policy), its own `LICENSE`, its own source tree
under `src/process_kit/` and its own contract suite under `tests/`.

It is built and installed as a wheel, and the smoke test runs it from
outside the checkout, so the package works without this repository and
without either consumer.

**It is not a dependency of `chatgpt-use` yet, on purpose.** The package is
not published, and a published wheel that declared an unpublished
dependency would break `uv tool install chatgpt-use` for everybody. The pin
comes when the package has a registry to be pinned from; until then the
consumer keeps its own bounded capture and #85 does the wiring.

### The public API is six things

`CommandSpec` (what to run), `ProcessPolicy` (how to supervise it), `run`
(the one entry point that creates the child and owns its lifecycle),
`RawResult` (what the run produced), `stop_left_running` (how a caller
ends a child that was handed back) and `left_running_of` (how a caller gets
the child a FAILED run could not stop). No shell DSL, no plugin callbacks, no
sync/async abstraction, and no consumer's vocabulary.

### The result is one typed vocabulary (#84)

The set is closed, and each end is its own type: `Exited`, `TimedOut`,
`Cancelled`, `Capped`, `CaptureFailed`, `IncompleteCapture` and
`SpawnFailed`. Three rules:

- **the captured output is BYTES.** The library never decodes; a consumer
  decodes with its own error policy (`chatgpt-use` replaces undecodable
  bytes, `agent-isolation` keeps them with `surrogateescape`).
- **a return code only when the child supplied one.** A child that was
  killed by the deadline did not choose an exit status, and the `-9` the
  operating system reports for a killed process is not its answer. A spawn
  failure has none either.
- **complete, partial, truncated and stopped have ONE definition each.**
  *Complete* means the captured bytes are the whole output, *partial* that
  they are a prefix, *truncated* that the byte cap is why, and *stopped*
  that WE stopped the child.

A spawn failure is NOT a non-zero exit, and it says which it is:
`SpawnFailureKind` separates a missing executable from a command that cannot
be executed, and carries the `errno` and the message.

### The runner owns every descriptor, and there is one thread

The runner multiplexes the child's pipes with `selectors.DefaultSelector`:
one loop reads stdout and stderr, writes stdin, watches the deadline and the
cancel flag, and takes the child down when the policy says so.

A thread per pipe is the obvious way to write this, and it is why a
thread-based runner needs a watchdog for its own watchdog. A writer blocked
on a pipe nobody reads cannot be stopped, only waited for, and a reader
blocked on a pipe a descendant holds open cannot be joined either: both are
threads that outlive the call that started them, holding a descriptor and a
payload. One loop owns the descriptors, so when `run` returns every pipe
is closed and no thread of the package is still alive. The standard library
is enough for it: `selectors`, `subprocess`, `os.killpg` and a
`threading.Event` for the cancel flag. No third-party runtime
dependency, and no async layer the synchronous consumers would have to cross.

### The capture that did not finish stops the group it owns

When a child finishes but the pipe never reaches EOF inside the drain grace,
the capture is incomplete - and the OWNED group is stopped, so the
descendant that held the pipe open does not outlive the run that started it.
This is the promise the deadline keeps, extended to the case where the child
is already gone: `chatgpt-use`'s own capture has always killed the tree
after the drain grace, and a library that did not would be a regression.

The direct-child strategy never signals a group, so there the descendant
keeps running, and only the read ends are closed. The two strategies differ
in exactly this, and the difference is the caller's to make.

### A read error is not a cap, and it is not a hang either

A pipe that fails under the reader is not a pipe that hit its limit, and it is
not a pipe that waits for ever either. The three are different facts and they
get different outcomes: a cap is `Capped` (truncated, and the child may
have been stopped for it), a pipe that FAILED is `CaptureFailed` (partial,
and not truncated), and a pipe that is still OPEN is `IncompleteCapture`.

A failed pipe STOPS the child, in both strategies: a pipe nobody reads blocks
the child that writes to it, so a runner that kept waiting for that child
would wait for ever - and with no deadline, for ever. The failure is not
dressed up as a timeout or a cap: it says what happened, because a caller
that has to tell "the output was cut short" from "the output could not be
read" cannot do it from an exit status.

A library that reported a failed read as a cap would tell a caller that the
output hit a limit that was never reached, and `truncated` would stop
meaning what it says.

### The child is owned from the moment it is started

Every way out of the runner ends with the child stopped the way the strategy
promised and the descriptors closed: the deadline, the cancel flag, the byte
cap, a failed pipe, and an exception. The setup of the supervisor is inside
the same try as the loop, because a descriptor that would not register leaves
a STARTED child behind - and a started child that nobody cleans up is the
failure mode this package exists to prevent.

An exception is PASSED ON to the caller and never swallowed into a result. A
result says how a run ended; an exception says the runner itself broke, and
the two are not the same thing.

### The direct-child strategy does not wait for the child

The deadline ends the WAITING, and nothing after it may push the answer past
that moment. So the owned group - which this invocation created and owns -
may wait a bounded moment for the child it stopped, while the direct child may
not be waited for at all: it is POLLED, never waited for, and one that did
not take the signal is left to the caller.

A child this user may not be able to signal - a `sudo` that changed the uid -
is the case this is about. A `wait()` for it would add a second the caller
never asked for, and the answer would arrive late for a child that was never
going to die anyway.

### A child that refused the signal is handed back, not lost

The direct-child strategy promises that the deadline ends the WAITING, and
the child it could not signal stays alive. That promise is only honest if
the caller can still reach the child: a `Popen` that lives inside `run`
and dies with it is a handle nobody has, and a live process nobody holds
is a process nobody can stop.

So the child is HANDED BACK. `RawResult` carries `left_running`: a
`LeftRunning` with the CHILD ITSELF and whether the group it leads belongs
to this invocation, and `stop_left_running` stops it - the group only when
this invocation created it - and reaps it so it does not stay behind as a
zombie. There is no callback and no registry: the handle is in the result,
where the caller can see it.

THE HANDLE IS THE PROCESS, NOT A NUMBER THAT NAMES IT. A pid is not an
identity: the operating system hands the number to somebody else as soon as
the process is gone, so a handle that carried only a number could stop a
stranger's process, or a stranger's whole group. The handle keeps the
process itself, and the process is not reaped while the handle holds it, so
its number stays reserved and cannot be reused under the library's feet. A
child that died on its own is not signalled again, and the answer says
whether the child is really gone - a signal the operating system refused is
not a stopped child.

This also makes `stopped` honest. It means WE stopped the child, and a child
that refused the signal was NOT stopped: the run says `TimedOut`, the result
carries the child, and `stopped` is `False`. A `TimedOut` that hid a live
child would promise something the runner cannot deliver.

### The leader is not reaped until the cleanup is done

The exit of the child is noticed WITHOUT reaping it (`waitid` with
`WNOWAIT`), and the leader is reaped after the pipes are drained and the
group is settled. A reaped leader's pid may be handed to another process,
and the group it led may be handed to another group - so a group kill sent
AFTER the reap can land on a stranger's group, and checking that the leader
is gone does not save it: the leader is gone and the group is not the same
group any more. While the leader is ours - a zombie keeps its pid - the
group id is ours too, so the owned group is stopped while it is still this
invocation's.

The ownership is PROVED before the signal goes out, and the proof is the
same question asked without reaping: the leader has to be waitable as our
child. A leader we cannot ask about - one somebody else reaped, or one
whose question failed - is a leader whose number may be somebody else's by
now, so the group is left alone: reaching for it could stop a stranger's
processes. There is no fallback to the poll, which reaps: the package
supports Linux only, and a fallback that quietly gave the ownership up
would put the group back in the hands of a number that may belong to
somebody else. A question that failed is a failure to ANSWER, and it is
passed on to the caller: the run cannot promise an ownership it cannot
prove.

The exit status is taken from the operating system with `waitpid`, and not
with `Popen.wait()` or `Popen.poll()`. When the child has been reaped by
somebody else, CPython turns the `ECHILD` into the status 0 - so a command
that failed would be reported as a command that succeeded. A run that cannot
know the status says so: it raises, rather than report a status that was
made up. The runner never reports a zero it did not get.

The consequence is a limit of the promise, and it is stated rather than
hidden: a descendant that LEFT the group on its own is not stopped by the
group kill. A group kill is not a containment mechanism, and this package
does not pretend otherwise. What must never happen is the opposite - the
cleanup must not reach out of its own group.

### An exception does not lose the child

A run that ends in an exception still owns the child it started, and the
cleanup stops it the way the strategy promised. The error that propagates is
the one that broke the run - a `KeyboardInterrupt` stays a
`KeyboardInterrupt` - and it is never masked by the result or by a failure
of the cleanup. A child that REFUSED the signal is not lost with the error:
the handle travels WITH the error (`left_running_of`), and the caller owns
the child from then on. A cleanup that failed itself is reported beside the
original error, never over it.

There is no registry and no process manager behind this: the handle is the
process object the runner already holds, and the caller ends the child the
way the strategy promised.

### The deadline bounds the child, and the capture has a window of its own

The deadline is the budget for the CHILD's own execution, and nothing the
runner does to the child may push the answer past it. The CAPTURE is the
one thing that may answer later: a child that ends on its own may leave a
descendant holding the pipe, and the readers are given the strategy's drain
grace to reach EOF. That window is a separate, bounded budget - the drain
grace, or the settle window where the strategy has none - and it is not
taken away from a run that was STOPPED: a run that spent its budget has its
readers closed at once.

This is the behaviour of the runner `chatgpt-use` had, and it is kept on
purpose: the deadline is the child's, and the drain grace was always a
budget of its own. What was wrong was the WORDING - a promise that nothing
after the deadline may push the answer past it, while the drain grace did
exactly that - and the wording is what changed here. The contract is now
said the way it behaves, and a test pins it: the answer may come after the
deadline, by the drain grace and by no more.

### The payload is written in chunks, and the loop keeps its turn

The runner writes ONE chunk of the payload per turn and comes back to the
loop, where the deadline and the cancel flag are looked at. A write that
took the whole payload would keep the runner inside the write, and the
limits are on the RUN: a run that used up its budget, or that was
cancelled, has to be able to end while the payload is still in flight.

### The licence and the copyright holder are the repository's

The package is developed inside this repository until its own repository
and its own owner are confirmed, so it ships the repository's MIT licence
and the repository's copyright holder - unchanged, and checked by a test
in THIS repository (the package's own suite stays standalone and carries no
check that reaches outside it).

The holder is what changes with the standalone owner, and it changes then:
until that owner is confirmed, the package claims nothing of its own.

### The deadline wins the race with an exit it noticed late

The wait loop asks three questions in an order, and the order IS the
contract: was this run cancelled, is the budget gone, and has the child
finished. The cancel flag is asked first and wins over the deadline,
because the flag names THIS run and the deadline is a general budget - and
over an exit noticed in the same breath, because a run whose flag was set
is a cancelled run even when the child happened to be finishing at that
moment. The deadline wins over an exit, because a run that used up its
budget is not a run that finished inside it - and the runner cannot know
when the child actually finished, only that it had finished by the time the
runner looked.

THE CHILD IS POLLED LAST, AND THAT IS NOT A DETAIL. `Popen.poll()` REAPS the
child, and the operating system may hand a reaped child's pid to somebody
else - so a signal sent after a poll can land on somebody else's work, and a
group kill can land on somebody else's group. While the child is ours, its
pid is ours too, so the flag and the budget are asked while that is still
true, and the child is polled after them.

So an exit noticed after the budget was gone is a TIMEOUT, and a run that
reports a timeout carries no exit status: the child never chose one. The
runner polls often enough that the window between the child's own end and
the runner's notice is one poll interval, and the rule is the same in that
window every time: the budget is what the runner saw.

### A missing working directory is not a missing command

`FileNotFoundError` is ENOENT for a missing executable AND for a missing
working directory, and the two are different facts a human has to be told
apart: the first is a typo in the command, the second is a typo in the
directory. The operating system names the path it could not open, so the
classification uses that name: the executable is missing when the name IS the
executable, and everything else is `OTHER` - a guess is worse than saying
"something else".

### The result is a contract, not a convention

`RawResult` refuses the combinations the contract does not allow: an
exited run always carries the child's own exit status, a run we stopped never
carries one, a spawn failure carries neither an exit status nor any output,
and the captured output is bytes. A run that left a child running carries the
handle to it, and a finished run may not carry one. The spawn failure itself is checked too: its
kind is a kind, its errno is a number or nothing, and its message is text. The values are checked where they are
built, so a consumer does not have to defend itself against a result that
could not have come out of a run.

`stopped` follows the same rule: it means WE stopped the child. A cap
the child reached on its own - it wrote more than the cap and finished a
moment later - stopped nothing, so the run is not stopped even though the
output is a prefix. The return code is what tells the two apart, and a child
that refused the signal is the third case: the runner tried, the child is
still there, and the run stopped nothing.

### What moved, and what did not

`CommandSpec` and `ProcessPolicy` moved into the package unchanged, as
ADR 0006 planned: they import nothing of this project, and the package's own
tests are now their tests.

`chatgpt-use`'s own bounded capture (`adapters/process/output.py`) stays
where it is until #85 wires the call sites. Two implementations of the same
mechanics therefore exist for one more issue, and that is the price of the
ordering ADR 0006 chose: the strict library lands with the integration, not
before it, so no consumer's behaviour changes in the middle of the move.

### The consumers keep their own contracts

The mapping is the consumer's, and the package does not carry it:

| Outcome | `agent-isolation` | `chatgpt-use` |
|---|---|---|
| `Exited` | the child's own return code | `exited` |
| `TimedOut` | 124, the timeout diagnostic, NO captured output | `timed_out` |
| `SpawnFailed`, missing | 127, `command not found` | `missing=True` |
| `SpawnFailed`, other | 126, the operating system's reason | `missing=True` |
| `IncompleteCapture` | the caller's own contract | `pipe_held` |
| `CaptureFailed` | the caller's own contract | the caller's own contract |

`agent-isolation` returns NO captured output on a timeout today, and the
library's partial bytes must not turn that into one: the consumer maps the
outcome and keeps its own promise.

## Consequences

- **The library is its own project with its own version.** `0.1.0` is
  immutable; a consumer pins a released version; a release never depends on
  a moving branch. The changelog and the README say so.
- **The package pulls in nothing.** The standard library and nothing else,
  and its own test proves it: every import in the package is either the
  standard library or the package itself.
- **The proofs are on real processes.** The contract suite starts real
  children: a deadline that stops one, a group that takes its descendants
  with it, a direct-child strategy that leaves a descendant alone, a pipe a
  descendant holds open, a missing executable, a command that cannot be run.
- **The call sites are not wired yet.** #85 is that work, and until it lands
  `chatgpt-use` keeps its own capture and its own diagnostics.
- **The repository name is NOT open any more.** #86 asked for the name and
  the ownership to be confirmed before the package was bootstrapped in its
  own repository, and ADR 0011 is the answer: the package lives in
  `gazon1/pgroups`, and it ships the licence and the copyright holder of
  the repository it was cut out of.
- **#86 is NOT finished by this change.** The package EXISTS, it is built as
  a wheel, it has its own version and its own suite, and it has its own
  repository (ADR 0011) - but the rest of #86 (the registry, a published
  release a consumer can pin) is `gazon1/pgroups` #4 step 7, so #86 stays
  open. The half of it that was a decision - the name and the owner - was
  not a coding task, and guessing it would have created a repository under
  the wrong name.

## Rejected

- **A package that only carries argv, cwd and env** — that is what the
  go/no-go gate was for, and the mechanics above are the answer: it is more
  than that.
- **A decoded result** — the library would pick one consumer's error policy
  for the other, and a path byte that is not valid UTF-8 must not be dropped
  on the way to a snapshot.
- **One `End` enum with a `returncode` that may be a lie** — a killed child
  has no exit status of its own, and a `-9` that looks like one is how a
  caller mistakes a timeout for a command that failed.
- **A `chatgpt-use` dependency on an unpublished package** — it would break
  the installation of the published wheel.

## Next

- #85 — wire `chatgpt-use`'s call sites to the library, and keep every
  current diagnostic.
- #86, the rest of it — the registry the package is published to, and the
  repository it is bootstrapped in: a name and an owner, confirmed before the
  fact, and then the release both consumers pin.
