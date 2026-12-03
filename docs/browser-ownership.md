# Browser ownership, the surface lock and cancellation

- **Status:** the investigation #6 asked for, written against the code that exists.
- **Issue:** #6 (parent #21); it is the design input for #14, #15 and #16.
- **Scope:** who owns what, where the one lock is taken, what may happen while a
  turn is running, and how a cancellation reaches its owner.

Everything below describes the **actual implementation**:
`src/chatgpt_use/adapters/browser/process.py` and
`src/chatgpt_use/infrastructure/surface_lock.py`.

This document was written while a Rust binary shared the same lock file, so
some rows cite it by path and line (`src/channel.rs:…`). That binary has since
been removed (#20): those citations are HISTORY — they record which behaviour
the port had to match, not code you can open. The behaviour itself is
unchanged and is checked by `tests/python/test_surface_lock.py`, which takes
the lock with the same OS primitive a second implementation would use
(`flock` on Unix).

## 1. The resources, and who owns them

| Resource | Shared by | Owned by one invocation | May a timeout kill it? |
|---|---|---|---|
| The ChatGPT **account** — the thing that rate-limits | every process on the machine, and the other tools in the family (`chatgpt-imagegen`) | nobody | no |
| The **surface lock** at `~/.chatgpt-web.lock` | every process that wants a ChatGPT turn | nobody | no |
| The Chrome **profile / daemon** | every `chrome-use` session on that profile | nobody | **never** |
| The **`chrome-use` session daemon** | every invocation that names the same `--session`, and other agents' sessions | the session, not the invocation | **never** |
| The **tab** | every invocation that names the same `--session` | nobody | **never** |
| The `chrome-use` **CLI process** | nobody | yes — the only thing a deadline may stop | yes |
| A **receipt** at `~/.chatgpt-use/requests/<id>.json` | every process, by id | the run that wrote it | no |
| A **cancel marker** `<id>.<token>.cancel` | the owner run and whoever cancels it | the token names one run | no |

The consequences that the rest of this document depends on:

- `--session` selects a **tab**, and a tab is not a mutex. Two sessions are two
  tabs in one account, and the account is what rate-limits.
- The **only** process an invocation may stop is the `chrome-use` CLI it
  spawned itself, in both implementations: `src/proc.rs`'s `stop_child` and
  the Python `_reap` terminate, grace, kill and reap that one process and
  nothing below it (#37). §1.1 says why the tree below it is not ours.
- A timeout never decides whether a prompt was submitted. An ambiguous
  submission is never resolved by sending again.
- A **cancelled child** is the same kind of ambiguity: the process adapter
  knows that it killed the child, not whether the prompt it carried had
  already reached ChatGPT. It reports `submitted: unknown` and the layer
  above, which knows, says what it knows. Only a cancellation that happens
  *before* the lock is taken may claim `submitted: no` — there the browser
  was never touched.

### 1.1 What `chrome-use` leaves behind, and who owns it

Issue #3 asks for the ownership of `chrome-use`'s own helper processes before
any descendant cleanup is added. The answer is taken from the `chrome-use`
documentation the CLI itself ships (`chrome-use skills get core`, version
1.5.296) — the tool that owns those processes says what they are:

| Process | Started by | Lives | Owned by | May we stop it? |
|---|---|---|---|---|
| The `chrome-use` CLI | us, the invocation | as long as the command runs | **this invocation** | **yes** — this is the one thing a deadline may stop |
| The **session daemon** | the first command of a `--session`; later commands *reuse* it ("a command run from another directory reuses the live daemon carrying the same tag, so tabs and refs survive") | across invocations, until it goes idle ("the daemon closes them when it goes idle") | the **session** — every later invocation with that name, and every other agent using it | **no** |
| The **native host** | the extension in the user's Chrome, at the browser's demand | with the browser | the **extension / the user** | **no** |
| **Chrome** itself | the user; `chrome-use` only drives it (a `reconnect` may restart it, with `--silent`) | as long as the user keeps it open | the **user** | **no** |

Two facts make the conclusion unavoidable:

- the daemon is **not** per invocation — it is per *session name*, and it is
  deliberately long-lived, because the tabs and the refs it holds have to
  survive from one command to the next ("created ownership persists across
  daemon restarts for the same named session");
- the CLI keeps it alive with **keepalives every 10 seconds** while a command
  runs, so the daemon outlives the command that started it — it is not a child
  that dies with us.

So the tree below the `chrome-use` CLI is **not** invocation-owned: killing it
would take away the session — its tab, its refs, and the daemon another
invocation (or another agent, on the same machine) is using. The Python port
therefore stops **exactly** the process it spawned, and nothing else: no
process-group kill, no name matching, no descendant sweep.

Both implementations follow that rule (#37): the Rust reference used to build a
kill list from the child's tree and its process group, which could contain the
session daemon. It now stops the one process it spawned, with the same order
and the same bounds as the Python adapter, so the two leave the same processes
alive and the same processes dead.

### 1.2 What a shutdown of the parent does to the child

The parent is not allowed to be shut down over the child's head: the child
would go on driving the shared browser with nobody watching. The owner of that
policy is the lifecycle layer — `ShutdownCoordinator` in
`src/chatgpt_use/infrastructure/lifecycle.py` (the infrastructure layer, the
one both the CLI and the browser adapter may import), which the CLI's dispatch
runs (`coordinator.running()`), not the subprocess adapter (#36). A host that owns
its own shutdown keeps it: the previous SIGTERM disposition is restored and
called once every owned child is gone.

The child registers before it is created, and the creation itself is
shielded against a cancellation (`_spawn_guarded`): in the one moment when
the parent may hold a running process it cannot yet stop, a SIGTERM must not
find the default disposition and kill the parent before it can stop the child
it just made — so the creation finishes, whatever it produced is stopped and
reaped, and only then does the cancellation continue.

What it buys, and where it stops:

| How the parent stops | The child | Where |
|---|---|---|
| SIGTERM (POSIX), lifecycle owner running | stopped and reaped first; then the host's own handler runs, or the parent dies of the signal when the host had none | I24 |
| Ctrl-C (any platform) | stopped and reaped: the interrupt is a cancellation of the run, and the cleanup covers every `BaseException` | I25 |
| SIGKILL (POSIX) | **left running** — no handler can run | below |
| `TerminateProcess` (Windows) | **left running** — no handler can run | below |
| SIGTERM, no lifecycle owner (a library user, a non-main thread) | **left running** — the adapter installs no disposition, so the default one applies | I29 |

The last three rows are the boundary of the guarantee, and it is the **same on
every platform**: the child is stopped when the parent is stopped *in a way
the parent can observe*, and only while the lifecycle owner is holding the
disposition. A stop the parent cannot observe leaves the child behind
everywhere, and so does a parent that never ran the owner — the adapter no
longer decides how the process ends (#36), so the default disposition applies
and the child survives. Both cases are tested
(`test_a_parent_without_the_owner_leaves_its_child_behind`) rather than left
as a silent gap.

Two limits of the owner itself, both deliberate and both recorded in the
decisions table (§9): it takes the disposition on POSIX only, and only on the
main thread — a run started from another thread has no bridge. The signal
wiring grows into the channel (#15) once that layer owns the process
lifecycle; this module is where it lives until then.

The registration is the **process's**, not a run's: a signal handler is
process-wide, so concurrent runs share one coordinator. A run that finishes
early gives nothing back while another run still owns a child, a SIGTERM
cancels all of them, and the host's shutdown runs once the last of them is
done — not before, or a sibling's child would be left running. A signal that
arrives while **no** run owns a child is not swallowed either: there is
nothing to wait for, so the host's shutdown runs at once.

A host that owns its own SIGTERM handler keeps it. The coordinator puts the
previous disposition back and calls it after the children are stopped; a host
that installed none still exits the way it did before — of the signal it was
sent. That is the difference from the interim arrangement, where the adapter
replaced the host's handler and never called it.

## 2. The one lock

| Property | Value | Where |
|---|---|---|
| Path | `~/.chatgpt-web.lock` — deliberately **outside** `~/.chatgpt-use/` | `src/channel.rs:3892` (`lock_path`), `Paths.surface_lock` in `src/chatgpt_use/infrastructure/paths.py` |
| Primitive | `fcntl.flock(LOCK_EX \| LOCK_NB)` on POSIX, `msvcrt.locking` on Windows | ADR 0001, `src/chatgpt_use/infrastructure/surface_lock.py` |
| Taken by | `Channel::connect`, once, before the browser is touched | `src/channel.rs:1557`, `:1568` |
| Held until | the channel is dropped, i.e. connect → close | `src/channel.rs:3613` (the `SurfaceLock` comment) |
| Wait | poll every 250 ms, bounded by `max(--timeout, 1)` seconds | `src/channel.rs:3645`, `lock_wait_limit` at `:3743` |
| Busy | `--busy fail` refuses at once: `busy`, "not waiting (--busy fail)" | `src/channel.rs:3682` |
| Cancelled | a queued run that is cancelled stops waiting: `cancelled`, "nothing was sent" | `src/channel.rs:3702` |
| Give up | `busy`, naming the holder | `src/channel.rs:3715` |
| Holder line | `chatgpt-use <pid>\n`, written at offset 0, best effort | `src/channel.rs:3731` |
| Never | the lock file is **not** deleted; the OS releases the lock when the descriptor closes | `src/channel.rs:3885` |
| Open failure | the run **fails** (`error`): no lock, no browser. The Rust reference warns and continues instead — see §9 | `src/chatgpt_use/infrastructure/surface_lock.py` |
| Lock failure | a lock error that is **not** contention (a filesystem that does not lock, a bad descriptor, a deadlock) also **fails** (`error`). Contention alone — `EACCES`/`EAGAIN`, or the Windows lock and sharing violations — is `busy` | `src/chatgpt_use/infrastructure/surface_lock.py` (`_try_lock`, `_is_contention`) |

The file is not deleted for a reason: `flock` and `LockFileEx` live on the
inode. Unlinking it would let a third process lock a *new* inode while the
old holder still holds the old one, and the mutual exclusion would be gone.

The holder line is the shared vocabulary with the other tools in the family:
one line, `<tool> <pid>`. `holder_label` (`src/channel.rs:3871`) turns it into
"chatgpt-use (pid 123)" and degrades to "another chatgpt turn" for anything
else — an empty file, a stale remnant, garbage. A waiter line has to be
legible; the safety comes from the lock, not from the label.

## 3. `--session` selects a tab, not a mutex

`--session` is the `chrome-use` session name. The default is the shared
`chatgpt-web` session (`src/channel.rs:44`), so **every command drives the
same tab** unless it is told otherwise. Two runs with different session names
get two tabs — and still share one account.

That is why the lock is on the surface and not on the session:

- The account rate-limits by request count. Two tabs sending at the same time
  is still two requests from one account, and the user pays for it.
- `connect` is destructive on a shared tab: it navigates the tab to a new
  chat. A second `ask` that starts mid-turn does not merely race the first
  one — it *blows the first one's page away*. This is recorded in the Rust
  source next to the lock (`src/channel.rs:3613`): the lock was widened from
  per-turn to per-channel for exactly that reason.

So the tab cannot be the unit of exclusion, and the session cannot be either.

## 4. Where each entry point sits

| Entry point | Takes the surface lock | Can send a turn | Where |
|---|---|---|---|
| `ask`, `run`, `review`, `work`, `refresh` | yes | yes | `src/cmd/ask.rs:199`, `run.rs:27`, `review.rs:58`, `work.rs:66`, `refresh.rs:41` — all through `Channel::connect` |
| `serve` | **yes, once at startup — held for the server's whole lifetime** | yes | `src/cmd/serve.rs:724`: one channel, reused for every request, served serially |
| `agent-mcp` | yes, per tool call, with `busy_fail: true` | yes | `src/cmd/agent_mcp.rs:691` — it returns `busy` at once instead of queueing |
| `resume` | yes, through `Channel::attach` | **no** | `src/cmd/resume.rs:103` — it connects, pins the conversation and only observes |
| `cancel` | **only on the dead-owner route** | no | `src/cmd/cancel.rs` — see §5 |
| `status` | **no** | no | it reads the receipt and nothing else |

`status` deliberately never takes the lock: it has to answer while another run
holds the surface, which is the whole point of a receipt. `cancel` takes it
on exactly one route, and that route drives the browser, so it serializes like
a browser operation.

## 5. Cancellation ownership and the lock order

`cancel` picks one of four routes from the receipt (`src/cmd/cancel.rs:173`,
`route()`):

| Route | When | What it does | Takes the lock? |
|---|---|---|---|
| **Settled** | the request already ended | nothing | no |
| **Signal** | the owner is a live CLI run | signals that one process, from the pid in the receipt | no |
| **Marker** | the owner is a live `agent-mcp` server | writes `<id>.<token>.cancel`; the server watches it | no |
| **Attach** | the owner is gone and the receipt names a conversation | attaches to that conversation and stops the generation server-side | **yes** |

Two of those deserve their reasons stated:

- An `agent-mcp` owner is **not** signalled. Its `pid` is the whole server; a
  signal would end every request it holds. The marker carries the owner's
  token, so a refused duplicate, a stale marker and a later retry cannot act
  on each other.
- The dead-owner route is not a free read: it opens a tab and stops a reply
  that is still generating. It is a real browser operation, so it serializes
  like one.

The lock acquisition order is fixed:

```
process starts
  └─ Channel::connect
       ├─ cooldown check            ← may refuse before any lock or browser
       ├─ SurfaceLock::acquire      ← the single serialization point
       │    ├─ try_lock             → owned, continue
       │    ├─ busy_fail            → busy, nothing opened
       │    ├─ cancelled while queued → cancelled, submitted: no
       │    └─ deadline             → busy, naming the holder
       ├─ find chrome-use, open the tab, wait for the composer
       └─ run the turn
            └─ close() / drop       ← releases the lock
```

The order is the guarantee: **acquire before the browser**. A waiter blocks
before it opens a tab, which is what keeps two runs from reattaching to each
other's conversation.

## 6. The invariants

Every guarantee below names the code that enforces it and the test that proves
it. A guarantee without a deterministic test is a claim, not a gate.

| # | Invariant | Enforced by | Proven by |
|---|---|---|---|
| I1 | Global ChatGPT request concurrency is exactly 1. A run that cannot take the surface lock fails instead of touching the browser. | the surface lock (`src/channel.rs:1568`, `SurfaceLock.acquire`) | `test_two_sessions_serialize_globally`, `test_a_lock_that_cannot_be_opened_fails_closed` |
| I2 | The lock is taken before the browser is touched; a waiter never opens a tab. | the order inside `Channel::connect` | `test_a_contended_lock_gives_up_with_busy` (the waiter is refused without a browser) |
| I3 | The lock is released when the channel closes, and the lock file is never deleted. | the `SurfaceLock` value's lifetime | `test_the_lock_file_is_never_deleted`, `test_the_lock_is_free_again_after_the_holder_exits_normally` |
| I4 | A holder that is killed leaves no stale lock. | the OS, on descriptor close | `test_the_os_releases_the_lock_when_the_holder_is_killed` |
| I5 | The wait for the lock is bounded and reports `busy`, naming the holder; a wait limit that is not a finite number of seconds is refused. | `lock_wait_limit`, the poll loop, `_wait_limit` | `test_a_contended_lock_gives_up_with_busy`, `test_a_wait_limit_that_is_not_a_number_of_seconds_is_refused` |
| I6 | A queued run that is cancelled stops waiting and has sent nothing. | the cancel check in the poll loop | `test_a_queued_caller_that_is_cancelled_stops_waiting`, `test_a_queued_caller_that_is_cancelled_as_a_task_stops_waiting`, `test_a_cancelled_waiter_does_not_leak_its_descriptor` |
| I7 | A deadline stops the invocation-owned child within deadline + grace. | `proc::run`, the Python `run_process` | `test_a_hung_child_times_out_within_the_deadline_plus_the_grace` |
| I8 | A child that ignores the terminate is killed and reaped. | `TERM_GRACE` → `SIGKILL` → reap | `test_a_child_that_ignores_terminate_is_killed_and_reaped` |
| I9 | A cancelled caller cleans its child up and the cancellation propagates. | the shielded cleanup in `run_process` | `test_a_cancelled_caller_cleans_the_child_up_and_the_cancellation_propagates` |
| I10 | The shared browser, the daemon and other tabs are never collateral damage. | the kill list is built from our own child | `test_an_unrelated_browser_process_survives_a_timeout` |
| I11 | A failed child keeps its stderr and its exit status, and is classified apart from a timeout. | `ErrorKind::Timeout` / `Cancelled` / the non-zero exit branch | `test_a_child_that_exits_non_zero_keeps_its_stderr_and_exit_code`, `test_the_cancel_flag_stops_a_running_child` |
| I12 | The lock is the primitive the Rust binary uses, so the two exclude each other. | ADR 0001 | `test_the_lock_is_a_flock_and_not_a_posix_record_lock` (the primitive), `test_the_lock_excludes_the_windows_range_lock` (the Windows primitive), `the_rust_lock_and_the_python_lock_exclude_each_other` (the Rust suite: the real Python implementation and the real Rust implementation, both ways round) |
| I13 | `status` and `cancel` answer while the surface is held. | `status` reads the receipt; `cancel` only locks on the dead-owner route | owed by #16 (the Python `status`/`cancel`); the Rust side is `src/cmd/cancel.rs` |
| I14 | A runaway child cannot exhaust our memory: at most 4 MiB of each output stream is kept, the rest is drained and dropped. | the bounded drain in `run_process` | `test_a_runaway_child_cannot_eat_our_memory` |
| I15 | The deadline covers the output collection: a child whose pipes outlive it is stopped by the deadline, not by patience. The deadline is checked when the result is taken, so a late event loop cannot turn a deadline that has passed into a success. | the deadline in `_collect` | `test_the_deadline_covers_the_output_collection`, `test_a_result_that_arrives_after_the_deadline_is_a_timeout` |
| I16 | A second cancellation, arriving during the cleanup, does not skip the reaping. | the shielded cleanup in `_shielded` | `test_a_second_cancellation_does_not_skip_the_cleanup` |
| I17 | A lock error that is not contention fails closed; only contention is `busy`, and a deadlock is not contention. | `_is_contention` in the surface lock | `test_a_lock_that_cannot_be_taken_fails_closed`, `test_a_deadlock_is_not_contention` |
| I18 | A cancelled child is reported as `submitted: unknown` — the adapter does not guess whether the prompt landed. | `ProcessCancelled` | `test_the_cancel_flag_stops_a_running_child` |
| I19 | The cleanup stops the child this call started and nothing below it: a descendant of that child is still running after the deadline. The Rust implementation follows the same rule (#37). | `proc.terminate()` on the direct child only, in `_reap`; `stop_child` in `src/proc.rs` — no group kill, no tree walk | `test_the_cleanup_stops_our_child_and_leaves_its_descendant_alone` in both suites (the descendant's heartbeat keeps advancing after the timeout) |
| I20 | A child that cannot be confirmed reaped is reported as such: the message says it may still be running instead of claiming a cleanup that did not happen. A child that had already exited is reported as such too — it was never signalled. | `_reap`, `_stopped` | `test_a_child_that_cannot_be_confirmed_reaped_is_said_so`, `test_a_timeout_does_not_claim_it_killed_a_child_that_had_already_exited` |
| I21 | Every exit after the spawn cleans the child up, including an unexpected one: a cancel callback that raises does not leave the child running behind our back. | the cleanup handler in `run_process` | `test_a_broken_cancel_callback_still_stops_the_child` |
| I22 | The deadline covers the whole invocation, the creation of the process included: a child that is started late does not get a fresh budget, and a child that is up after the budget is gone is stopped at once. A creation that stalls cannot hold the caller either: the run returns within budget + `SPAWN_GRACE`, the error says the process was never created (the submission stays `unknown`, because a late child may still act before it is stopped), and the child that appears afterwards is still stopped and reaped. | the deadline in `run_process`; `give_up_at` and `_abandon` in `_spawn_guarded` | `test_the_deadline_covers_the_creation_of_the_process`, `test_a_stalled_creation_cannot_hold_the_caller` |
| I23 | The tree below the `chrome-use` CLI is not ours: the session daemon outlives the invocation and belongs to the session. The cleanup stops the child it started and nothing else — no group kill, no name matching, no descendant sweep (§1.1). | `proc.terminate()` on the direct child only, in `_reap` | `test_the_cleanup_stops_our_child_and_leaves_its_descendant_alone`, `test_an_independent_invocation_survives_another_ones_timeout` |
| I28 | The cleanup is idempotent: a second pass finds nothing left to signal, and it does not hang. | `_reap` is guarded by `proc.returncode is None` | `test_the_cleanup_can_run_twice` |
| I25 | An interrupt is not an `Exception`: a Ctrl-C that reaches the run stops the child too, instead of leaving it on the shared browser after the parent unwound. | the `BaseException` cleanup branch in `run_process` | `test_a_keyboard_interrupt_stops_the_child` |
| I26 | `--busy fail` never waits: it reports `busy` at once, whatever the wait limit is. | the `busy_fail` branch in `SurfaceLock.acquire` | `test_the_busy_policy_fails_at_once_and_never_waits` |
| I27 | A run that raises inside the guarded section gives the lock back: the surface is not left busy for a reason nobody can see. | `SurfaceLock.__aexit__` | `test_the_lock_is_released_when_the_run_it_guards_raises` |
| I24 | A parent that is shut down **observably** does not orphan its child: a SIGTERM to the parent cancels the run, the child is stopped and reaped, and only **then** does the host's shutdown run — its own SIGTERM handler if it installed one, the default disposition otherwise, so the exit status still says why. A stop the parent cannot observe (SIGKILL, Windows `TerminateProcess`) leaves the child behind on **every** platform — that is the boundary of the guarantee, not a gap in it (§1.2). Concurrent runs share one coordinator, so one that finishes early cannot take the bridge away from the other. | `ShutdownCoordinator` in `src/chatgpt_use/infrastructure/lifecycle.py` (owned by the CLI dispatch, not by the adapter), which the run joins before the spawn | `test_a_sigterm_to_the_parent_stops_the_child_it_started`, `test_the_hosts_own_handler_runs_after_the_children_are_stopped` (the handler sees zero owned runs and a dead child), `test_a_signal_with_no_owned_child_is_not_swallowed`, `test_a_run_says_what_it_owns_before_the_child_is_created`, `test_a_sigterm_during_the_creation_stops_the_child_it_made`, `test_two_concurrent_runs_share_the_signal_handler` |
| I29 | The subprocess adapter owns no process-wide signal disposition, and nothing else about how the process ends: a run outside the lifecycle owner keeps the host's disposition, so a SIGTERM then leaves the child behind — a documented, tested boundary rather than a silent gap. | `src/chatgpt_use/adapters/browser/process.py` has no `signal` import and no handler to take | `test_the_adapter_installs_no_signal_handler_of_its_own`, `test_a_parent_without_the_owner_leaves_its_child_behind` |
| I30 | A SIGTERM that arrives while the owner holds the disposition but no run owns a child is not swallowed: the host's shutdown runs at once, instead of the process living on as if nothing had been asked. | `_finish()` from `_on_term` in `ShutdownCoordinator`, when no run is registered | `test_a_signal_with_no_owned_child_is_not_swallowed` |
| I31 | An abandoned creation is still owned: a run that gave up on a stalled creation returns on time, but the child that creation produces is stopped and reaped, and a shutdown that arrives in the meantime waits for that cleanup instead of running over it. | `coordinator.defer` from `_abandon`, and `_finish_after_deferred` in `ShutdownCoordinator` | `test_a_shutdown_waits_for_the_child_of_an_abandoned_creation` |
| I32 | The lifecycle hold does not end — the host's disposition is not given back, and the event loop is not closed — while an abandoned creation still has a cleanup in flight. `running()` drains them first, then restores and runs the host's shutdown exactly once. | `_drain` in the `running()` exit of `ShutdownCoordinator` | `test_the_hold_does_not_end_before_the_abandoned_child_is_stopped` |
I13 is the one guarantee without a Python test yet: `status` and `cancel` are
not ported (#16). It is listed here because the design depends on it, and
because the port has to keep the split.

## 7. Race scenarios

| # | Scenario | What must happen | Invariant |
|---|---|---|---|
| R1 | Two `ask` runs start together | one owns the surface, the other waits; the wait is bounded and ends in `busy` if the holder is still there | I1, I5 |
| R2 | The holder is killed mid-turn | the OS releases the lock; the next run takes it; the request stays `submission_unknown` and is never resent | I4 |
| R3 | A cancel arrives while a run is queued | the run stops waiting, reports `cancelled` with `submitted: no`, and the surface is untouched | I6 |
| R4 | A cancel arrives while the owner is alive | the owner is signalled (CLI) or marked (`agent-mcp`); the canceller takes no lock and answers immediately | I13 |
| R5 | A cancel arrives after the owner died, with a recorded conversation | the canceller attaches and stops the generation server-side; it takes the lock, because it drives the browser | I13 |
| R6 | A turn runs past the deadline | the owned child is stopped, the lock is released with the channel, the request reports `timeout`; an ambiguous submission is never resent | I7, I8 |
| R7 | `status` runs during a turn | it answers from the receipt, without the lock and without the browser | I13 |
| R8 | Two runs use different `--session` names | they still serialize: two tabs, one account | I1 |
| R9 | A `serve` server is up | every other run waits on the lock for the server's whole lifetime — a property of the tool, not an artifact | I1, I5 |
| R10 | A third party deletes the lock file | mutual exclusion is lost. Nothing in this tool deletes it, and the file is never unlinked by the lock itself | I3 |
| R11 | A child leaves helpers behind when it is killed | the helpers outlive the call. The guarantee is "the child is stopped", not "the tree is stopped" — the tree is not ours (§1.1) | I7, I8, I23 |
| R12 | The lock file cannot be opened | the run fails with `error` and never touches the browser. There is no "go anyway" | I1 |
| R13 | The lock cannot be *taken* (a filesystem that does not lock, a bad descriptor) | the run fails with `error`, not `busy`: contention is a busy surface, a broken lock is a broken lock | I17 |
| R14 | A child leaves a descendant holding its pipes | the deadline ends the run: the child is gone, but the pipes are not, and only the deadline says so | I15 |
| R15 | A child leaves a descendant that outlives the timeout | the descendant keeps running: the cleanup stops the child this call started and nothing below it. The tree is not ours (§1.1) | I19, I7, I23 |
| R16 | The parent is killed with SIGTERM while the child runs | the child is stopped and reaped; then the host's own handler runs, or the parent dies of the signal when it had none | I24 |
| R17 | Another invocation is running its own `chrome-use` at the same time | its child is untouched: the cleanup is by process handle, never by name and never by group | I23 |
| R18 | A SIGTERM arrives **while the child is being created** | the run is registered before the creation starts, the creation is shielded: it finishes, the child it produced is stopped and reaped, and the host's shutdown runs as usual | I24 |
| R19 | The parent is killed with SIGKILL, or with `TerminateProcess` on Windows — or killed by SIGTERM in a process that never ran the lifecycle owner | the child is left running: no handler can run, or none is installed. The same on every platform (§1.2) | I24, I29 |
| R20 | Two runs own a child at the same time | they share one coordinator: a SIGTERM cancels both, each stops the child it started, and the host's shutdown runs once the last of them is done | I24 |
| R21 | The creation of the child stalls past the deadline | the caller returns within budget + `SPAWN_GRACE` and says the process was never created; the child that appears later is stopped and reaped by a cleanup of its own | I22 |
## 8. The recommendation on the lock's scope

**Recommendation: keep the lock exactly where it is — on the surface, taken
before the browser, held from `connect` to `close`. Do not narrow it, and do
not add per-session request locks.**

The narrower alternatives were considered and rejected on the facts above:

| Alternative | Why it is rejected |
|---|---|
| A lock per session name | Two sessions are two tabs in one account. The account is what rate-limits; the lock would stop protecting the thing that actually breaks. It is also explicitly forbidden. |
| A lock only around the submit | `connect` is destructive on a shared tab: it navigates the tab to a new chat. A submit-only lock still lets a second run move the tab under the first one's feet. |
| A lock per turn, released between turns | Same problem: the destructive part is `connect`, not the turn. |
| No lock, "the tab is enough" | The tab is not a mutex; this is what produced two prompts concatenated in one composer (`src/channel.rs`, the `SurfaceLock` comment). |
| An account-level request counter instead of a lock | A counter limits the *rate*; it does not stop two runs from being *in* the shared tab at the same time, and it cannot be shared with the Rust binary or with `chatgpt-imagegen`. |

**Could the lock be narrower while keeping request concurrency at 1?** Only by
splitting the guarantee in two — a per-account request limiter for the rate
and something else for the tab — and the second half would have to be a lock
anyway, taken over the same surface. That buys a wider lock on the account
and a narrower one on the tab, and the tab half is the one that needs the
mutual exclusion. The current single lock is the smaller design.

The test cases that keep the recommendation honest — each of them fails if the
lock is moved, narrowed or dropped:

1. `test_two_sessions_serialize_globally` — two processes, one surface, never
   both inside.
2. `test_a_contended_lock_gives_up_with_busy` — the wait is bounded and says
   who holds the surface.
3. `test_the_lock_is_free_again_after_the_holder_exits_normally` and
   `test_the_os_releases_the_lock_when_the_holder_is_killed` — the lock is
   released, by the owner or by the OS.
4. `test_a_queued_caller_that_is_cancelled_stops_waiting` — a queued run can
   be cancelled and leaves the surface alone.

## 9. What the Python port has, and what it still owes

| Piece | Where | State |
|---|---|---|
| The subprocess deadline, the cleanup and the typed outcomes | `src/chatgpt_use/adapters/browser/process.py` | done for the child's whole life (#2): the deadline covers the invocation, the output collection included. A stalled creation is bounded too (#38): the caller returns within budget + `SPAWN_GRACE`, the error says the process was never created, and the late child is stopped when it appears |
| The parent-shutdown bridge (a SIGTERM to the parent stops the child it started) | `ShutdownCoordinator` in `src/chatgpt_use/infrastructure/lifecycle.py`, §1.2 | **moved out of the adapter** (#36): the adapter owns no disposition; the lifecycle layer does, and the host's own handler runs after the children are stopped. Done for the stops a process can observe on POSIX; **not done on Windows** — a forced `TerminateProcess` runs no code, so the child is left behind until a Windows ownership mechanism exists. Signal wiring grows into the channel (#15) |
| The cross-process lock and its waiting policy | `src/chatgpt_use/infrastructure/surface_lock.py` | the primitive and the policy are in (#4, #5); the semantics of #4 refine them |
| The OS-level process and lock tests | `tests/python/test_process_lifecycle.py`, `tests/python/test_surface_lock.py` | done (#5) |
| The cross-implementation check (the real Python lock against the real Rust lock) | `src/channel.rs`, `the_rust_lock_and_the_python_lock_exclude_each_other` | done (#5) |
| The kill list below the child (the tree) | §1.1 | decided in #3, and now the **same in both implementations** (#37): the tree is not invocation-owned, so `src/proc.rs` stops exactly the child it started — `stop_child` replaced `kill_tree`, and the tree walk, the process-group sweep and the protected-subtree logic are gone |
| The DOM probes, the turn state machine, `ask`/`status`/`resume`/`cancel` | — | owed by #15, #16 |

The Rust sources stay until the Python port reaches parity; they are the
reference this document describes.

### The places where the Python port differs from the Rust reference

| Difference | Rust reference | Python port | Why |
|---|---|---|---|
| The lock file cannot be opened | warns and continues without the lock (`src/channel.rs:3667`) | **fails**: `error`, "refusing to touch the shared ChatGPT surface" | The migration plan's rule 4 ("concurrency stays exactly 1") outranks the convenience of starting anyway. The contract (`contract.json`) is silent here, so the rule decides. The Rust side owes the same fix before the two implementations are declared at parity — a follow-up, not a silent divergence. |
| The child's output | captured into two temporary files, read back capped (`src/proc.rs`, `Capture`) | captured from the pipes, drained with the same 4 MiB cap per stream | The guarantee is the same — the memory a child can take is bounded, and the child never blocks on a full pipe — but the mechanism differs. The pipes avoid temporary files; the Rust files avoid a reader thread per stream. |
| The deadline, and a stalled creation | set **after** `spawn()`, so a slow start does not eat the timeout (`src/proc.rs`); `Command::spawn()` itself is synchronous and unbounded, so a creation that stalls holds the caller for as long as it stalls | set **before** the spawn, so the deadline covers the whole invocation and a child that is up after the budget is gone is stopped at once; a stalled creation is bounded at budget + `SPAWN_GRACE`, and the late child is stopped when it appears (#38) | Issue #2 asks for a wall-clock deadline on *every invocation*, and #38 asks for the bound to hold when the creation itself stalls. The Rust side owes both: a deadline that starts when the child happens to be up is not one, and a synchronous spawn that never returns is precisely the stall #38 bounds on the Python side. This is a **recorded divergence, not parity** — the Rust implementation does not bound a stalled creation, and does not have the background cleanup that stops a child produced after the caller gave up |
| A cancelled child | the message claims "nothing was sent" (`src/channel.rs:4022`); the channel's `classify` later corrects the `submitted` field | the adapter reports `submitted: unknown` and claims nothing; the layer above, which knows, decides | The adapter knows that it killed the child, not whether the prompt had already reached ChatGPT. Migration-plan rule 6: an ambiguity is never resolved by assuming. The Rust channel does correct the field afterwards (`classify`, `src/channel.rs:222`), but the message it prints first does assume. The Python port keeps the honest value and leaves the decision to the layer that has the facts. |

### The decisions the implementation made where the requirements said nothing

| Decision | Kind | Consequence | Risk | Confirmation |
|---|---|---|---|---|
| The deadline covers the **whole invocation**, the creation of the process included | intended decision (a slow start must not buy the child a fresh budget; it is what issue #2 asks for) | a child that is up after the budget is gone is stopped at once, and the run is a timeout | the creation is not interrupted — that is what keeps a child from being lost — so the call is bounded instead: past budget + `SPAWN_GRACE` the caller returns and the child is stopped when it appears (#38). The Rust side sets the deadline after `spawn()` and has no equivalent bound, so it owes both fixes | needed — the Rust deadline start, and the stall bound, are still divergences |
| The shortest deadline is 100 ms (`MIN_TIMEOUT`) | implicit decision | a caller asking for less gets 100 ms | a caller that wants an immediate expiry does not get one | not needed — the CLI default is 300 s |
| A deadline that is not finite is refused | implicit decision | `inf` and `nan` are a `ValueError`, not a deadline that never expires | a caller that passed one has to fix it | not needed |
| The output cap is 4 MiB **per stream** | intended decision (Rust parity: `read_capped` is per file) | up to ~8 MiB of text is kept | a chatty child keeps more than a single combined cap would | not needed |
| The lock fails closed | implicit decision, taken from rule 4 | a broken lock path stops the run instead of racing | a user with an unwritable home cannot run at all | needed — see the follow-up above |
| Only contention is `busy`; a lock error fails closed | implicit decision, taken from rule 4 | a filesystem that does not lock stops the run instead of reporting a busy surface | a locked-by-something-else filesystem reports `error` where `busy` was reported before | not needed |
| A wait limit that is not finite is refused | implicit decision (the same rule as the deadline: `inf` and `nan` are not limits) | `inf` and `nan` are a `ValueError`, not a wait that never ends | a caller that passed one has to fix it | not needed |
| A cancelled child is `submitted: unknown` | intended decision (rule 6) | the envelope says "unknown" until the layer above knows | the caller has to look the state up instead of being told "no" | needed — the Rust side owes the same |
| Only the direct child is stopped | intended decision (#3: the tree below the `chrome-use` CLI is not invocation-owned — §1.1) | helpers of `chrome-use` may outlive the call | work of a timed-out invocation may continue | needed — the Rust side owes the same narrowing |
| The deadline is checked when the result is taken | intended decision | a late event loop cannot turn a deadline that has passed into a success | a run that finished in time but was noticed late is reported as a timeout | not needed |
| A child that cannot be confirmed reaped is reported as such | intended decision | the message says the child may still be running instead of claiming a cleanup that did not happen | the caller has to treat an unconfirmed cleanup as a possible survivor | not needed |
| The report says whether the child was signalled | intended decision | a child that had already exited is reported as "had already exited", not as "was killed" | the wording of a timeout is less uniform | not needed |
| An unexpected error still cleans the child up | intended decision | a cancel callback that raises stops the child before the error reaches the caller | the cleanup runs on every error path, so an error can take a little longer to surface | not needed |
| A hard-killed **Windows** parent leaves the child behind | implicit decision (the only Windows mechanism that would stop it — a job object with kill-on-close — would take the session daemon with it, and the daemon is not ours) | a `TerminateProcess` on the parent orphans the chrome-use child on Windows; the Rust reference has the same exposure | an orphaned chrome-use keeps driving the shared browser until it is stopped by hand | needed — a Windows host test is still owed, and the fix waits for the channel (#15) to own the signal wiring |
| The guarantee is the same on every platform: an **unobservable** stop (SIGKILL, `TerminateProcess`) leaves the child behind | intended decision (§1.2) — the promise is made about observable stops, not about kills no handler can see | no platform claims the child is stopped after a hard kill | a hard kill still orphans the child everywhere | not needed |
| The shutdown policy lives in the **lifecycle layer**, not in the process adapter | intended decision (#36) — a policy about how the process ends is not a low-level adapter's business, and a host that owns its shutdown must keep it | `ShutdownCoordinator` owns the disposition; the adapter registers what it owns and stops the child when its run is cancelled | a host that runs the owner keeps its own SIGTERM handler, which now runs *after* the children are stopped; a caller that does not run the owner has no bridge at all (I29), and that is written down and tested | needed — #15 grows this module into the channel layer |
| The owner takes the disposition on POSIX **and on the main thread only** | implicit decision — `signal.signal` may only be called from the main thread | a run started from another thread has no signal bridge | a SIGTERM in that case stops the parent without stopping the child | needed — #15 owns the signal wiring |
| The signal handler is **process-scoped and counted**, not per run | implicit decision — a handler is process-wide, so two runs would otherwise fight over it and restore a stale one | concurrent runs share one coordinator: a SIGTERM cancels all of them, and the host's shutdown runs only once the last child-owning run is done | a run in a process that embeds the adapter must accept that the handler belongs to the process | needed — #15 owns the signal wiring |

## 10. Running the tests

```bash
mise run test-os     # the OS process and lock tests only
mise run check       # the whole gate set, the tests included
cargo test --locked  # the Rust suite, including the cross-implementation check
```

All of them are offline: the children are fake executables written by the test,
and nothing in them reaches Chrome, chatgpt.com or the user's browser. The tests
consume no ChatGPT quota.

They synchronise through markers, not through sleeps: a waiting session says
when it has been blocked, and the cleanup says when it has started, so a test
cannot pass because the machine happened to be idle.

The cross-implementation check is in the **Rust** suite, because it needs both
implementations: `the_rust_lock_and_the_python_lock_exclude_each_other` runs
the real Python implementation as a child process and proves, both ways round,
that it and the Rust lock exclude each other on the same file. It is skipped
when `uv` is not installed, and it says so when it is.

The two primitive tests — `flock` against `lockf` on POSIX, `msvcrt.locking`
against `LockFileEx` on Windows — are *not* end-to-end Rust/Python tests: they
compare the two locking primitives, not the two implementations. The Windows
one opens the lock file the way the Rust binary opens it — shared, with
`FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` — and lets the
byte-range lock do the excluding. A share mode of zero would deny the other
side the *open* itself, and a busy surface would look like a broken lock.

## Links

- Contract: [`contract/contract.json`](contract/contract.json) — the arbiter
  for the error kinds, the exit codes and the paths.
- Architecture: [`adr/0001-python-migration.md`](adr/0001-python-migration.md) —
  the layers, the lock decision and the OS compatibility table.
- Migration plan: [`migration-plan.md`](migration-plan.md) — the phases this
  document feeds.
- Issues: #2 (deadlines), #3 (owned-process cleanup), #4 (lock semantics),
  #5 (the OS tests), #6 (this document), and the design input for #14, #15
  and #16.
