# ADR 0006 — the shared process library: command identity and supervision policy

- **Status:** accepted
- **Date:** 2026-12-07
- **Issues:** #81 (parent), #82 (command identity), #83 (supervision policy)
- **Supersedes:** nothing.

## Context

Issue #81 asks for the synchronous process machinery that chatgpt-use and
agent-isolation have in common to be pulled into one small standalone
library, with the two consumers keeping their own policy. It sequences the
work: the neutral API comes FIRST (#82, #83, #84), and the package comes
after it (#86), behind a go/no-go gate.

This ADR settles the two halves of that API that are pure data — what a
command IS, and how a run is supervised — and records the inventory both
issues ask for.

### The two consumers today

**chatgpt-use** owns the richer lifecycle. `adapters/process/output.py` is
the one bounded capture: both pipes are drained on their own threads into
byte-capped buffers, the cap is applied WHILE the pipe is read, the deadline
and the cancel flag are polled by one wait loop, the child is a session
leader so the whole tree dies with one `killpg`, and the drain is bounded
so a descendant that inherited the pipe cannot hang the caller.
`run_bounded` starts the child; `wait_bounded` waits on one the shell
started; both go through the same wait loop.

**agent-isolation** owns the deliberately different one.
`src/agent_isolation/runner.py` does NOT create a new session: its deadline
ends the WAITING, the signal to the direct child is best effort (a `sudo`
that changed the uid is root's from its first instruction), the pipes are
closed rather than read to the end, and the child is kept for best-effort
reaping at exit. Its ordinary path is `subprocess.run`. Its capture is
uncapped today, and stays uncapped.

The two lifecycles are NOT the same, and this ADR does not pretend they
are: the library has to support both, and a caller must be able to tell
which one it asked for.

### The inventory

Every synchronous launch site, and what each of its arguments IS.

The classification is the one the issues ask for:

- **command identity** — what to run: the executable and its argv, the
  working directory, the environment, the descriptors passed to the child;
- **policy** — how to supervise it: the deadline, the streams, the byte
  caps, the termination strategy, the drain grace. Reusable across calls;
- **per-invocation control** — belongs to ONE call: the cancel flag and the
  stdin payload;
- **private mechanism** — the implementation's own business: the poll
  interval, the reader threads, the `Popen` handle.

| Site | Argument | Class |
|---|---|---|
| `run_bounded` (output.py) | `argv`, `cwd`, `env`, `pass_fds` | command identity |
| | `timeout`, `cap`, `merge_stderr` | policy |
| | `cancelled` | per-invocation control |
| | `stdin` | per-invocation control |
| `wait_bounded` (output.py) | `proc`, `poll` | private mechanism |
| | `timeout`, `cap` | policy |
| | `cancelled` | per-invocation control |
| `SubprocessRunner` (runner.py) | `default_timeout`, `cap` | policy |
| | `cancelled` | per-invocation control |
| | `argv`, `cwd` | command identity |
| `run_oneshot`/`persistent_shell` (tools/shell.py) | `argv` (`sh -c`), `cwd`, `env` | command identity |
| | `timeout` | policy |
| | `cancelled` | per-invocation control |
| | `command`, `mode`, `state_dir` | consumer policy (permission gate, persistent state) |
| `GitFacade` (git/command.py) | `argv`, `cwd`, `env` | command identity |
| | `timeout`, `cap` | policy |
| | `cancelled`, `stdin` | per-invocation control |
| `grep` (tools/search.py) | `argv`, `pass_fds` | command identity |
| | `timeout`, `cap` | policy |
| | `cancelled` | per-invocation control |
| `upgrade` (infrastructure/upgrade.py) | `argv`, `cwd`, `env` | command identity |
| | `timeout` | policy |
| `Runner._exec` (agent-isolation) | `argv`, `env` (sanitized) | command identity |
| | `capture`, `timeout` | policy |
| | `input_text` | per-invocation control |
| | `dry_run`, the 124/127/126 mapping | consumer semantics |

Two things fall out of the table. First, the plumbing the two consumers
repeat is EXACTLY the command identity: argv, cwd, env — and the policy
around it: deadline, cap, streams. Second, the things that must NOT be
shared are the consumer's own: the shell's permission mode, the git
environment scrub, agent-isolation's sanitized environment and its
dry-run.

### What the value is meant to remove

Today each consumer re-derives the same plumbing at every call site:
chatgpt-use's shell builds `cwd`, `env` and `start_new_session` for its
`Popen` and hands the rest to `wait_bounded`; its git facade builds
`argv`, `cwd` and a scrubbed `env` for `run_bounded`; agent-isolation's
`Runner` builds `argv` and its sanitized `env` for both of its paths.
With the two values below, a call site names the command, names the policy,
and names the cancel flag — and the library owns the rest.

That is the INTENT, and not a result yet: **no call site uses these values**,
so the duplication above is still there. Two dataclasses are a shared
CONTRACT, not a proof that a standalone package is worth its cost. Whether
the duplication actually goes away is what the go/no-go gate in #81 (and the
spike before #86) decides — and the gate is allowed to say "no".

## Decision

Two immutable values, in two modules, plus the cancellation contract. Both
modules import NOTHING of either consumer and NOTHING but the standard
library: they are the parts that move to the standalone package in #86
unchanged.

### `CommandSpec` (`adapters/process/command.py`, issue #82)

```python
CommandSpec(
    executable: str,
    args: tuple[str, ...] = (),
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    pass_fds: tuple[int, ...] = (),
)
```

- **argv only.** No `shell=True`, no parser, no interpolation. An argument
  that contains a space, a quote or a metacharacter is ONE argument and
  stays one, all the way to `execve`. The only caller that turns text into
  `sh -c` is chatgpt-use's own permission-gated shell facade (#85), and it
  does that in the consumer.
- **three environments, not two.** `env=None` inherits, `env={}` is
  intentionally empty, and the two are never collapsed. The library never
  mutates `os.environ`.
- **deeply immutable.** The collections are copied on the way in and the
  environment is frozen, so a caller that keeps a reference to the dict it
  passed cannot change the command afterwards.
- **validated.** A non-empty executable, string arguments, usable
  environment names and values, non-negative descriptors.
- **no policy in it.** No timeout, no cancel flag, no cap, no termination
  strategy: a value that carries a deadline cannot be reused for a call with
  a different one, and one that carries a cancel flag would stop the wrong
  command when it was reused. The stdin payload stays out too — it is data
  for one call, not the identity of the command.

### `ProcessPolicy` (`adapters/process/supervision.py`, issue #83)

```python
ProcessPolicy(
    strategy: TerminationStrategy,
    timeout: float | None,
    streams: StreamMode,
    stdout_cap: int | None = None,
    stderr_cap: int | None = None,
)
```

- **the deadline is explicit.** `timeout` is a FINITE positive number of
  seconds, or `None` for no deadline. Zero is not a deadline — it is a run
  that must end before it starts — so it is REFUSED rather than read as
  "no deadline", which is what `run_bounded` does with it today
  (`timeout <= 0` means "no deadline" there). NaN, infinity and booleans are
  refused as well: a NaN deadline never fires (it compares false against
  everything), an infinite one is not a deadline but the absence of one, and
  a boolean is a number only because Python says so. The change is deliberate
  and lands with the integration in #85, where the call sites are; the old
  "no deadline" reading is kept at the consumer's own boundary, below.
- **the caps are bytes, applied while reading, and optional.** `None` means
  NO cap, which is what agent-isolation has today and what it keeps: the
  1 MB default is chatgpt-use's, and it is never applied globally.
- **the streams are three states.** `INHERITED`, `CAPTURED` and
  `MERGED` are different promises; a cap on an inherited stream is refused
  (nothing is captured, so there is nothing to cap), and a merged stream has
  one cap, because stderr has nowhere of its own to go.
- **the strategy has NO default.** There are exactly two:

  | Strategy | How the child is STARTED | What it STOPS | Legal when |
  |---|---|---|---|
  | `OwnedProcessGroup(drain_grace=None)` | in a FRESH session, so it leads a group of its own | the processes that are still IN that owned group | the group was created by THIS invocation |
  | `DirectChildOnly()` | in the CALLER'S session and process group, as any plain child (`start_new_session=False`) | the direct child, best effort; the pipes are closed, not read to the end | always: it never signals a group and never takes a new session |

  **What the group strategy guarantees, and what it does not.** The
  processes that are still in the owned group when the deadline arrives are
  stopped — AS FAR AS THE CALLER'S RIGHTS ALLOW. A signal to a group is
  BEST EFFORT: it reaches the members the caller may signal, and one that
  changed its credentials — a `sudo` that became root — may be beyond them.
  On Linux a successful `killpg` means the signal was delivered to AT LEAST
  ONE member of the group, not to every one of them. A descendant that LEFT
  the group on its own — it called `setsid()`, or changed its process
  group — is not in the group any more and is NOT stopped either. A group
  kill is not a containment mechanism: nothing here contains a tree that
  walks away from it. Stronger containment (cgroups, a subreaper) is a
  different mechanism, and it is not this one. A consumer that needs the
  processes to be stopped AFTER a privilege transition needs that other
  mechanism; `killpg` cannot be asked for it twice.

  The drain grace lives INSIDE the group strategy, because it is the only
  strategy with a drain to bound. A default would hand one of the two
  promises to a caller that never asked for it, and the two differ in what
  they kill: killing a group this invocation did not create kills somebody
  else's work.
  **The drain grace is REQUIRED wherever there are readers.** `None` means
  NO drain wait at all, and it is legal only when nothing is captured: a
  captured or merged stream HAS readers, and a reader that waits for an EOF
  a descendant holds open for ever is the hang this strategy exists to
  prevent. So `ProcessPolicy` refuses a captured or merged stream under the
  group strategy with no grace, rather than leave the next implementation to
  invent a default — "do not wait", "wait for ever" and "wait for some
  number nobody chose" are three different promises, and only the first is
  a value. chatgpt-use passes the two seconds it uses today, so its
  behaviour is unchanged.
- **the cancel flag is not in it.** `Cancellation` is a per-invocation
  control (anything with `is_set()`, which `threading.Event` satisfies).
  A policy that carried one would be reused with a stale flag.

### The runner owns the enforcement

A value cannot enforce what it knows nothing about. `OwnedProcessGroup()`
says WHICH PROMISE is wanted; it cannot say whether the process that is
running was really started the way the promise needs, because a value object
has no process. The enforcement is therefore the runner's contract, and it
is written down here so #84 and #86 implement it rather than rediscover it:

1. `OwnedProcessGroup` REQUIRES the runner to start the child in a fresh
   session (`start_new_session=True`), so the group is the child's own and
   this invocation owns it. The strategy decides how the child is LAUNCHED,
   not only how it is killed.
2. A group is NEVER terminated by pid: no `killpg` of a group this
   invocation did not create, no `killpg` of the runner's own group, no
   signalling of a pid somebody else owns.
3. `DirectChildOnly` NEVER calls `killpg`, and never takes a new session
   for the child — it does not acquire a group it did not ask for. The child
   INHERITS the caller's session and process group (`start_new_session=False`),
   exactly as a plain `Popen` child does; only the signal is narrowed, to the
   direct child, and the waiting always ends at the deadline even when the
   signal is refused.
4. The proofs are on REAL subprocesses, not on mocks: a child that leaves
   the group is not stopped, a descendant that holds the pipe open ends the
   drain at the grace, and the direct-child mode answers within its deadline
   even when the signal is refused.

None of this is checked in `ProcessPolicy.__post_init__`: there is no
process there to check. The values NAME the promises; the runner keeps them.

### The runner creates the child

The library has ONE way to start a process: it takes a command and a policy
and owns the whole lifecycle — the `Popen`, the streams, the deadline, the
cancellation and the cleanup. `run_bounded` and `wait_bounded` are NOT two
public entry points of that library. The second one exists today because the
shell adapter had to build its own `Popen`: it needs the argv, the filtered
environment and the persistent wrapper, and it hands the child over to be
waited for. A library that creates the child removes that reason. The shell
adapter keeps what is its own — the permission gate, the `sh -c`, the
environment filter, the persistent state — and hands over a command and a
policy.

Two owners of a child is the failure mode this design exists to prevent: the
one that starts it and the one that cleans it up can disagree about the
deadline, the caps or the strategy, and the disagreement shows up as a hang.

**Checked against the real call sites, not assumed.** `wait_bounded` has
exactly ONE caller — the shell adapter's `_collect` — and `run_bounded` has
five: the git facade's three, the grep tool and the handoff runner. The only
`Popen`s outside the shared capture are the shell adapter's two. So the
second path is not a consumer's need; it is the shell adapter's own child.
And that child needs nothing the runner cannot express: its argv is
`sh -c …`, its environment is the filtered one, its cwd is the caller's,
`start_new_session=True` is the group strategy's launch rule, and its pipes
are the captured stream.

One parity detail, found by looking rather than by assuming: the shell's
`Popen` does NOT set `stdin`, so its child INHERITS this process's stdin,
while the shared capture hands a child with no payload a `DEVNULL`. The two
are not the same promise. #85 has to decide which one the shell keeps — it
is a behaviour change either way, so it belongs in the parity tests, not in
a migration that assumes the two already match.

**One open question for the spike (#81).** agent-isolation keeps an `atexit`
reaper for the children it could not stop, because a process that changed its
uid cannot be waited for, and it stops waiting at the deadline. The shared
runner must not lose that ownership: it may not leak the `Popen` out as a
public API, and it may not grow a global process registry of its own. If
that cannot be shown, the direct-child lifecycle stays where it is — a
third, more complicated architecture is the worse outcome.

### The legacy zero is a real value today

The library's deadline is strict; the CONSUMERS' is not, and the difference
is a live behaviour, not a hypothetical one:

- `run_bounded`/`wait_bounded` read `timeout <= 0` as **no deadline**
  (`adapters/process/output.py`);
- chatgpt-use's own `--bash-timeout 0` means **unlimited** — the CLI help
  says "0 = unlimited", and the MCP server's banner prints "no timeout"
  for it (`cli.py`, `adapters/mcp/remote.py`).

So the strict contract cannot simply be dropped on the old call sites: a
caller that passes zero today gets an unlimited run, and a strict policy
would turn it into an error. The rule is therefore:

1. the LIBRARY stays strict — `None` is no deadline, a positive number is a
   deadline, and zero or a negative one is refused;
2. the CONSUMER translates its legacy budget at ITS OWN boundary, before a
   policy is built: a non-positive legacy budget becomes `None` there, which
   is the same run it is today.

That translation belongs to the consumer, not to the library: a shared
helper for it would carry one consumer's legacy into the other. In
chatgpt-use it is `adapters/tools/shell.py`'s `_deadline()`, and it is applied
before the wait, so the old behaviour is kept exactly. The same boundary is
where #85 builds the shell's policy.

### Where the code lives, for now

In this repository, as two leaves under `adapters/process/`, next to the
bounded capture they are meant to sit beside: `command.py` and
`supervision.py`. They import nothing of the project, so #86 can move them
into the standalone package unchanged, together with `output.py`'s
mechanics, and this repository can pin an immutable version of it.

They are not wired into any call site yet. #85 builds chatgpt-use's shell
facade over them, #84 gives the library its one typed result, and #86 owns
the package, its version and its contract suite.

## Consequences

- **The two lifecycles stay different, on purpose.** chatgpt-use's group
  strategy and agent-isolation's direct-child strategy are separate values
  with separate tests; neither consumer acquires the other's behaviour.
- **A timeout of zero is an error in the LIBRARY**, and so is a NaN, an
  infinity and a boolean. No consumer sees a change: each one translates its
  legacy budget at its own boundary (`_deadline()` in the shell today), so
  "zero means unlimited" survives the migration. The strictness lands with
  the integration, not with the value.
- **The group kill is not containment.** It stops the processes that stayed
  in the group, as far as the caller's rights allow, and it says so in the
  docstring, in the ADR and in the tests. A stronger guarantee would need
  another mechanism, and it is not claimed.
- **A captured stream needs the drain grace.** The group strategy without a
  grace is refused for a captured or merged stream, and the reason is
  written down: an unbounded wait is a hang, and a default nobody chose is
  a promise nobody made. chatgpt-use passes the two seconds it uses today.
- **The library creates the child.** One way in, one owner of the process;
  `run_bounded` and `wait_bounded` are not two public API surfaces of it.
- **The library stays neutral.** No shell parsing, no permission mode, no
  host environment policy, no browser lifecycle, no launcher, no namespace
  code. The browser's asyncio `chrome-use` process is out of scope: it is
  a different lifecycle and stays where it is.
- **The behavioural proof lands with the code that acts on it.** That a group
  strategy really kills only an owned fresh group, and that the direct-child
  strategy never signals a group, is proved by the supervisor's own
  real-process tests (#85, #86) - not by the values, which only NAME the two
  promises.
- **The result vocabulary is still open.** #84 owns it: one typed raw
  result, bytes before decoding, and the five ends a caller has to tell
  apart.

## Rejected

- **One timeout field with a hidden kill strategy** — a correctness and a
  host-safety regression: agent-isolation would acquire `killpg` and
  `start_new_session` by accident.
- **A callback or plugin strategy** — an open set lets a caller invent a
  termination rule the library cannot reason about. Two strategies, closed.
- **The cancel flag inside the policy** — a reusable value with a stale flag
  in it cancels the wrong command.
- **The stdin payload inside the command** — it is data for one call, and a
  spec that carried it would be copied around with yesterday's input.
- **A shell DSL in the library** — the library is argv-only; the shell
  facade is chatgpt-use's, and it is where the permission gate lives.

## Next

- #84 — one typed raw result and the spawn-failure contract.
- #85 — chatgpt-use's `Shell` facade over the library.
- #86 — the standalone package, its contract suite and the pin.
