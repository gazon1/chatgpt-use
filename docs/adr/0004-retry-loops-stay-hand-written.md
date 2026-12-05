# ADR 0004 — the retry loops stay hand-written

- **Status:** accepted
- **Date:** 2026-12-05
- **Issue:** #50
- **Supersedes:** nothing.

## Context

Issue #50 asks for the hand-written retry and backoff loops in the Python
browser channel to be replaced by [Stamina](https://github.com/hynek/stamina)
where that is possible, and for the result to be recorded either way.

Stamina is a good library: retries with exponential backoff and jitter, a
bundled `Attempt` outcome, `timeout`, and no exception noise. The question
this ADR answers is narrower: **does any loop in this codebase actually get
simpler because of it?**

## Decision

**No loop in this codebase is eligible. `stamina` is not adopted, and the
dependency is not added.**

Every retry-like construct here is one of two things, and neither is what
Stamina retries:

1. **Outcome-based polling.** The loop continues while an *observation* says
   "not ready yet" — a DOM read, a page state, a receipt state. The call
   inside the loop is not the same call each time: it probes, acts, and probes
   again, and the stop condition is a domain fact (`Observation.ready`,
   `ReceiptState.completed`), not an exception.
2. **A state machine with contractual error kinds.** The code branches on
   `ErrorKind.rate_limited`, `cancelled`, `incomplete`,
   `SubmitFailureKind.ambiguous`, `End.capped` and `End.pipe_held` to decide
   what to do next. A retryable kind becomes a *different* final answer, not
   the same call tried again.

The inventory below is the evidence. Every entry records what issue #50
asks for: what is repeated, whether it is idempotent, the exact
retryable exception/outcome classes, the attempt and deadline behaviour, the
cancellation behaviour, the side effects, and the classification.

## The inventory

### The browser channel — `adapters/browser/turn.py`

**`_attach_connector` — the mention menu (`turn.py:492`)**

- **Repeats:** types `@name` into the composer, then reads the mention menu.
- **Idempotent:** only after an explicit `_clear_composer` — a repeat types
  into a live composer.
- **Retryable condition:** `_count(seen) != 1` — a DOM state, not an
  exception.
- **Attempts / budget:** 3 (`_MENTION_ATTEMPTS`); a 2.5 s menu wait capped by
  `deadline.at`; 0.25 s poll.
- **Cancellation:** surfaces as `ErrorKind.cancelled` from
  `page.type_text`; not swallowed.
- **Side effects:** composer typing, composer clearing, a composer click. No
  submission.
- **Class:** ineligible — outcome-driven, and it mutates the composer.

**`_clear_composer` (`turn.py:635`)**

- **Repeats:** `page.clear_composer(...)` then `page.fingerprint(...)`.
- **Idempotent:** yes — clearing an empty composer is a no-op.
- **Retryable condition:** `fingerprint.n == 0` — a value, not an exception.
- **Attempts / budget:** 5 (`_CLEAR_ATTEMPTS`); 0.3 s sleep; each call
  bounded by `deadline.remaining(...)`.
- **Cancellation:** only via `deadline.remaining()` raising
  `ErrorKind.timeout`.
- **Side effects:** composer mutation only.
- **Class:** ineligible — success is a fingerprint value, so there is no
  exception set to decorate.

**`_wait_idle` (`turn.py:608`)**

- **Repeats:** `page.state(...)` — read-only.
- **Idempotent:** yes.
- **Retryable condition:** the page is busy (`state.stop` or
  `state.tool_active`) or unreadable (`state is None`, which is *never*
  reported as idle).
- **Attempts / budget:** until `min(now + _IDLE_WAIT (10 s), deadline.at)`;
  0.5 s poll; the turn's `Deadline` is the authority.
- **Cancellation:** not polled; `deadline.remaining` raises
  `ErrorKind.timeout`.
- **Side effects:** none.
- **Class:** ineligible — "wait until the page is idle" has no Stamina
  representation.

**`_await_user_turn` (`turn.py:785`) — the submit receipt**

- **Repeats:** `self._user_turns(deadline)` — read-only.
- **Idempotent:** yes; repeating is its whole purpose.
- **Retryable condition:** a rising user-turn predicate
  (`user_turn_rose`). A read failure raises `AppError`; anything that is
  not `ErrorKind.cancelled` becomes
  `SubmitFailure(SubmitFailureKind.ambiguous, ...)`.
- **Attempts / budget:** a window from `SUBMIT_WINDOWS = (3, 5, 5)`, capped
  by `deadline.at`; 0.3 s poll.
- **Cancellation:** `ErrorKind.cancelled` is re-raised immediately and never
  swallowed.
- **Side effects:** none.
- **Class:** ineligible — the loop must *distinguish* ambiguous from
  cancelled, and its stop condition is a domain predicate.

**`_observe` (`turn.py:833`) — the turn state machine**

- **Repeats:** `page.state(deadline.left())`, plus a server verdict every
  `SERVER_CHECK_EVERY = 10` polls.
- **Idempotent:** yes, read-only.
- **Retryable condition:** a set of *outcome kinds* — `ReadingKind.detached`,
  `state.limited`, an unreadable state, `state.stop or state.tool_active`,
  an unpinned dip, and the settle counters `stable_polls` / `idle_count`.
- **Attempts / budget:** the turn `Deadline`; `POLL_INTERVAL = 2.0`.
- **Cancellation:** `_cancel_requested()` is checked after each nap and
  escalates to `_stop_generation`; the nap is sliced, so a cancel is seen
  within 0.2 s.
- **Side effects:** none directly, but `_reattach` may click Retry and
  re-navigate.
- **Class:** ineligible — a multi-outcome observation loop with counters and
  escalation, not one operation retried.

**The rate-limit ladder (`turn.py:101`, used at `turn.py:936`)**

- **Repeats:** dismiss the dialog, wait, read the server verdict.
- **Idempotent:** yes — a read and a dialog dismissal.
- **Retryable condition:** `state.limited` — a page flag.
- **Attempts / budget:** a fixed ladder `_RATE_LIMIT_BACKOFF = (20, 45, 90)`
  seconds, indexed and capped at 90 s. When the next rung would overrun the
  deadline the loop *raises* `AppError(ErrorKind.rate_limited)` rather than
  retrying.
- **Cancellation:** the nap is cancel-aware; the dismissal re-raises
  `ErrorKind.cancelled`.
- **Side effects:** clicks the dialog's dismiss control.
- **Class:** ineligible — a three-rung product decision, terminated by a
  deadline check, triggered by a page flag.

**`_stop_generation` (`turn.py:1097`)**

- **Repeats:** read the current conversation, click **Stop**, read the server
  record.
- **Idempotent:** **no** — every iteration presses Stop in the user's tab.
- **Retryable condition:** the turn record is unreadable, or does not match
  the conversation id.
- **Attempts / budget:** `_STOP_GIVE_UP = 20` s; 2.0 s sleep.
- **Cancellation:** a cancelled read is converted to
  `ErrorKind.cancel_requested`; the final server read deliberately does not
  propagate the cancel.
- **Side effects:** a Stop-button click per iteration.
- **Class:** ineligible — repeating clicks in a live browser.

**`await_record` (`turn.py:1188`)**

- **Repeats:** `self._server_final(min(30 s, deadline.left()))` — read-only.
- **Idempotent:** yes.
- **Retryable condition:** `turn is None` or `judge_record(turn) is None`.
  An expired deadline raises `ErrorKind.incomplete`.
- **Attempts / budget:** the turn `Deadline`; naps of
  `min(_AWAIT_POLL = 5, deadline.left())`.
- **Cancellation:** the flag stops the *wait*, not the generation — the reply
  may still be arriving. This is deliberate and documented.
- **Side effects:** none.
- **Class:** ineligible — a deadline-bounded poll.

**`_upload_images` (`turn.py:1240`)**

- **Repeats:** reads the upload state; the upload itself happens once.
- **Idempotent:** yes after the single upload.
- **Retryable condition:** the upload step is not yet `settled`; a
  `failed` step raises `AppError(ErrorKind.error)`.
- **Attempts / budget:** until the deadline expires; 0.4 s sleep.
- **Cancellation:** checked at the top of every iteration, raises
  `AppError(ErrorKind.cancelled, submitted=Submitted.no)`.
- **Side effects:** one file-picker upload. No submission.
- **Class:** ineligible — the decision is a DOM state tuple.

**`_nap` (`turn.py:1494`)**

- **Repeats:** nothing — it is a sliced sleep helper.
- **Class:** ineligible — a sleep is not a retry.

### The browser channel — `adapters/browser/conversation.py`

**`wait_composer` (`conversation.py:192`)**

- **Repeats:** `page.composer(remaining)` — read-only.
- **Idempotent:** yes.
- **Retryable condition:** `state.composer` is false. `state.limited`
  raises `AppError(ErrorKind.rate_limited)`; `ErrorKind.timeout` and
  `ErrorKind.cancelled` are re-raised; any other error leaves the state
  unknown and the loop keeps polling.
- **Attempts / budget:** 15, 20 or 30 tries depending on the call site; each
  attempt bounded to 20 s; 1.0 s sleep.
- **Cancellation:** propagates.
- **Side effects:** none.
- **Class:** ineligible — bounded poll-until-true.

**`connect` — the candidate ladder (`conversation.py:240`)**

- **Repeats:** opens a candidate URL; a candidate that neither became ready
  nor showed a login page is tried **once more**.
- **Idempotent:** yes — the retry is preceded by `page.close(...)`, so no
  tab is opened twice.
- **Retryable condition:** `not opened.ready and not opened.login` — a page
  state. `ErrorKind.timeout` and `ErrorKind.cancelled` are fatal.
- **Attempts / budget:** one retry per candidate, pause
  `min(RETRY_PAUSE = 3, deadline.left())`.
- **Cancellation:** `ErrorKind.cancelled` is re-raised by the failure
  handler; the sleep itself is not cancel-aware but is at most 3 s.
- **Side effects:** tab open/close and a navigation to `chatgpt.com`.
- **Class:** ineligible — candidate enumeration with a one-shot retry, and
  side-effecting tab churn.

**`_open_project_page` (`conversation.py:467`)**

- **Repeats:** `page.project_ready(...)` — read-only.
- **Idempotent:** yes.
- **Retryable condition:** the project page is not ready.
- **Attempts / budget:** until the deadline expires; 0.5 s sleep.
- **Cancellation:** only via `deadline.remaining`.
- **Side effects:** one navigation.
- **Class:** ineligible — poll-until-ready against a SPA.

### Recovery — `adapters/browser/recovery.py`

**`_retry_once` (`recovery.py:218`)**

- **Repeats:** **nothing** — it is a single `page.click_retry(...)` press,
  guarded by `self.retried`.
- **Idempotent:** **no** — it is a click in the user's browser. The code
  enforces at-most-once per turn.
- **Retryable condition:** the probe shows both a loading page and a Retry
  button, and enough budget is left (`deadline.left()` exceeds
  `retry_settle + settle_poll`).
- **Attempts / budget:** at most one click; `RETRY_SETTLE = 15`,
  `RETRY_BACKOFF = 2`, `PROBE_WINDOW = 20`, recovery window
  `RECOVERY_WINDOW = 45`, all inside the capped recovery deadline.
- **Cancellation:** `_cancel_requested()` raises
  `AppError(ErrorKind.cancelled)`; a cancel during the press is re-raised.
- **Side effects:** the Retry-button click.
- **Class:** ineligible — a one-shot action by policy, not a retry policy.

**`_settled` (`recovery.py:315`)**

- **Repeats:** `self.observe(settle)` — read-only.
- **Idempotent:** yes.
- **Retryable condition:** `Observation.ready`; `ErrorKind.timeout` ends the
  window as `None`, `ErrorKind.cancelled` becomes a cancellation error,
  anything else is re-raised.
- **Attempts / budget:** a settle deadline capped by the caller's; 1.0 s poll.
- **Cancellation:** checked at the top of every iteration.
- **Side effects:** none.
- **Class:** ineligible — poll-until-ready on an observation enum.

**`_nap` (`recovery.py:345`)** — a sliced sleep; ineligible.

### The application layer

**`send_attempts` (`application/channel.py:178`)**

- **Repeats:** `self._attempt(...)` — a whole turn: typing, submit,
  observation.
- **Idempotent:** **no** — it submits a prompt to ChatGPT. The safety comes
  from the trigger, not from idempotence.
- **Retryable condition:** exactly one exception class —
  `PromptRejectedTooLong`. Every other error propagates. An expired budget
  raises `AppError(ErrorKind.timeout, submitted=Submitted.no)`.
- **Attempts / budget:** at most `REDUCTION_SCHEDULE`'s 5 entries; each
  attempt gets `deadline.remaining(...)` of the one shared deadline; the
  surface lock and the session are held across all attempts.
- **Cancellation:** not handled here; a cancel propagates as
  `AppError(ErrorKind.cancelled)`.
- **Side effects:** prompt submission into the shared tab.
- **Class:** ineligible — the retry is a *business* policy (cut context), and
  each attempt is a different payload.

**`_attempts` (`application/ask.py:286`)** — an async generator of attempt
payloads, pulled again only after `PromptRejectedTooLong`; each payload is
strictly smaller, and exhaustion raises
`AppError(ErrorKind.not_submitted, submitted=Submitted.no)`. **Class:**
ineligible — a policy generator, not an exception retry.

**The agent loop (`application/agent_loop.py:198`)** — repeats
`ports.send(...)` and executes tool calls. Not idempotent (tools write
files). Bounded by `MAX_INVALID_REPLIES = 5`, `MAX_CALLS_PER_RESPONSE = 25`
and `MAX_CALLS_PER_RUN = 200`. **Class:** ineligible — the loop *is* the
feature.

**`--loop` (`application/workflows.py:569`)** — repeats a "Continue the
TASK" turn until the task is done. Not idempotent, no exception-driven retry
at all (`_send_once` explicitly does not re-send). **Class:** ineligible.

**`_wait_settled` (`application/lifecycle.py:423`)** — repeats
`receipts.load(request_id)` until the receipt is terminal
(`ReceiptState.completed` or `failed`); 45 s give-up, 0.5 s poll.
**Class:** ineligible — poll-until-terminal-state.

### The adjacent infrastructure

| Site | Repeats | Idempotent | Retryable condition | Attempts / budget | Cancellation | Side effects | Class |
|---|---|---|---|---|---|---|---|
| `infrastructure/filelock.py:50` `file_lock` | `try_lock()` on a sidecar file | yes | the boolean "not locked yet" — not an exception | `timeout=None` waits for ever; a finite timeout raises `LockTimeoutError`; 0.01 s pause | none — synchronous | creates the sidecar file | ineligible (blocking, non-async) |
| `infrastructure/surface_lock.py:86` `acquire` | `_try_lock(fd)` | yes | busy / cancelled / deadline passed | 60 s wait limit, 0.25 s poll | `cancelled()` polled each pass; the fd is closed on every exit | creates the lock file, writes the holder line | ineligible (mutual exclusion, not failure retry) |
| `adapters/process/output.py:139` `_await` | `proc.poll()` | yes | none — it classifies the ending into `End.exited / cancelled / timed_out / capped / pipe_held` | the caller's timeout; poll interval | a `threading.Event` polled each pass | spawns and kills the child | ineligible (one operation, several terminal outcomes) |
| `adapters/process/output.py:363` `_Drain.run` | `stream.read()` to EOF | yes | `OSError`/`ValueError` marks the output truncated | the caller's byte cap | none (daemon thread) | consumes the pipe | ineligible |
| `adapters/mcp/remote.py:290` `drain` | `self.pending()` | yes | not empty yet | the caller's timeout; 0.05 s beats | none | none | ineligible |
| `adapters/mcp/remote.py:889` `_read_body` | `await receive()` | yes | not an `http.request`, too large, too slow | `BODY_READ_TIMEOUT = 30` for the whole body | anyio cancel scope; the slot is released in a `finally` | holds a concurrency slot | ineligible |
| `adapters/mcp/server.py:302` `_report_progress` | sends a progress notification | yes | none — a heartbeat | every 15 s, forever | anyio task cancellation | MCP notifications | ineligible |
| `adapters/http/transport.py:85` `read_body`, `:151` `wait_for_disconnect` | read the body / wait for a disconnect | yes | `BodyTooLarge`, `BodyTimeout` | `BODY_READ_TIMEOUT = 30`, 1 MB cap | anyio cancel scope | none | ineligible |
| `adapters/browser/process.py:340` `_spawn_guarded`, `:483`, `:701` | awaiting the child / a shielded cleanup | yes | the child was cancelled or stalled | the caller's budget plus a spawn grace | caught deliberately, the cleanup is shielded and the cancel re-raised | spawns and kills `chrome-use` | ineligible (process lifecycle) |
| `adapters/browser/process.py:534` `_collect`, `:583` `_drain` | read the child's output | yes | deadline passed, cancelled, wait error | the caller's deadline, polled | the cancel flag is polled each pass | reads the pipes | ineligible |
| `infrastructure/lifecycle.py:223`, `:243` | await deferred child cleanups | yes | none | bounded by the cleanups | shielded wait | kills abandoned children | ineligible |
| `adapters/browser/js/open_and_refresh.js:8`, `:29` | poll for a dialog / a Refresh button | yes | not found yet | 20 × 300 ms | none | clicks in the page | ineligible (and it is JavaScript) |

### The loops that are not retries at all

Parsing and serialization loops (`domain/structured.py`,
`application/delegation.py`, `application/tool_protocol.py`,
`domain/turn.py`), the path walk in `adapters/tools/executor.py:760`, and
the cooldown escalation in `infrastructure/throttle.py` are not retry
constructs and were not considered further.

## Why Stamina does not fit

Two facts close the remaining doors:

- **The budget is a domain value.** `Deadline` (`domain/turn.py`) is a
  monotonic budget the domain owns and hands down. Stamina's `timeout` is a
  duration inside the retry decorator, which is a different thing: the code
  that has to honour a `Deadline` cannot delegate it. Several of the loops
  above *raise* when the budget runs out instead of retrying.
- **Stamina has no anyio backend.** Its async support is asyncio and Trio, and
  the MCP adapter drives its threads with anyio.

And the two closest candidates — `_clear_composer` (`turn.py:635`) and
`file_lock` (`filelock.py:50`) — *grow* under Stamina rather than shrink:
the loop becomes a decorator around a block that has to re-raise the
domain's own error kinds, and the custom `LockTimeoutError` and the
`timeout=None` semantics have to be rebuilt around Stamina's model.

## Consequences

- **No new dependency.** The lockfile stays as it is.
- The loops keep the vocabulary the domain uses: a wait that ends in
  `Observation.ready` or `ReceiptState.completed`, not in an exception that a
  decorator caught.
- If a loop ever *is* "call this until it succeeds, with a backoff", it is
  Stamina's shape, and this ADR is what a later reader has to argue with.

## Rejected

- **Adopting Stamina for one or two loops** — the two closest candidates grew
  rather than shrank, so the dependency would have been bought for nothing.
- **A blanket rule that every `while` becomes a retry** — the loops that
  matter are not retries, and rewriting them as ones would have hidden the
  error kinds the contract fixes.
- **A generic retry abstraction** — issue #50 forbids it unless multiple
  real call sites justify it, and there are none.
