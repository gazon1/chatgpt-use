# Failure-semantics corpus for ChatGPT-Web-as-backend transports

A repository-neutral set of cases for anything that drives an authenticated
ChatGPT Web conversation on behalf of a coding agent. Each case is specified by
**observable browser state and a required outcome**, not by API shape, so it
can be run against any implementation regardless of architecture.

The last column says what chatgpt-use does today. "fail" and "partial" entries
are real and kept on purpose: a corpus that only lists passes is marketing.

Terms: *conversation id* = the `/c/<id>` segment once the first turn is
persisted; *pinned* = the implementation has recorded that id for the session.

## 1. Conversation identity

| # | Precondition (browser state) | Action | Required outcome | Forbidden outcome | chatgpt-use |
|---|---|---|---|---|---|
| 1.1 | Fresh chat, no `/c/<id>` yet | Send turn 1 | Turn lands; id recorded after persistence | Erroring because there is no id yet | pass (unpinned `None` always passes) |
| 1.2 | Pinned `/c/A`; tab now shows `/c/B` (sidebar click) | Send turn N | Steer back to `/c/A` once, then send | Sending into `/c/B` | pass (`verify_convo` → `reopen_pinned`, then fail-closed) |
| 1.3 | Pinned `/c/A`; steer-back also lands on `/c/B` | Send turn N | Hard error naming the drift | Answering from `/c/B` | pass (fails closed) |
| 1.4 | Pinned `/c/A`; the conversation was deleted server-side | Send turn N | Error, no new chat created silently | Silently starting `/c/C` and continuing | pass (reopen fails → error) |

## 2. Reconnect during generation

| # | Precondition | Action | Required outcome | Forbidden outcome | chatgpt-use |
|---|---|---|---|---|---|
| 2.1 | Pinned `/c/A`, assistant is mid-generation, tab closed by another process | Wait for the turn | Reopen `/c/A`, keep observing, return the completed reply | Reporting a bare timeout | pass (`reopen_pinned`; generation lives server-side) |
| 2.2 | No id yet (turn 1 never persisted), tab closed | Wait for the turn | Explicit "nothing to reconnect to — rerun" | Guessing a conversation | pass |
| 2.3 | Single poll fails while the page hydrates | Keep observing | No reattach on one miss | Reattaching on a single failed poll | pass (`LOST_POLLS_BEFORE_REATTACH = 3`) |

## 3. Ambiguous submit

| # | Precondition | Action | Required outcome | Forbidden outcome | chatgpt-use |
|---|---|---|---|---|---|
| 3.1 | Prompt filled; Enter pressed; page unresponsive after | Caller retries "the send" | Failure is typed *ambiguous*; caller must not resend | A generic error that reads as retryable | pass (`SubmitFailure::Ambiguous`) |
| 3.2 | Enter swallowed; composer NOT cleared; no new user turn | Fallback | Click send button once; confirm by a new user turn | Second Enter | pass |
| 3.3 | Enter landed; generation started (send button became stop) | Fallback fires anyway | Fallback must be inert | A duplicate prompt | pass (selector matches nothing once generating) |
| 3.4 | Submit already happened; tab dies before any receipt | Recovery | Reattach to `/c/A`; never re-send | `reopen_fresh` + resend | partial — the prompt is never re-sent, but the reference ends the turn instead of reattaching (the port reattaches) |

## 4. Completion observation

| # | Precondition | Action | Required outcome | Forbidden outcome | chatgpt-use |
|---|---|---|---|---|---|
| 4.1 | Enter swallowed, composer already cleared, previous turn present | Observe | Must NOT return the previous turn's text | Scraping the previous turn as this turn's answer | pass (evidence = new user turn rendered, not "composer empty") |
| 4.2 | Slow React clear after a successful submit | Observe | Must NOT count as a failed submit | Duplicate send | pass |
| 4.3 | Reply streams for minutes with no DOM change | Observe | Heartbeat, no false timeout | Timing out on silence | pass |

## 5. Cross-process contention (not in the original list; routine, not edge)

| # | Precondition | Action | Required outcome | Forbidden outcome | chatgpt-use |
|---|---|---|---|---|---|
| 5.1 | Two agent processes share one browser session | Both send | Turns serialize; neither clobbers the other's tab | Interleaved prompts in one chat | pass (turns serialized across processes) |
| 5.2 | Another process closes the browser before your turn 1 | Send turn 1 | Open a fresh chat and continue | Erroring | pass (`reopen_fresh`) |
| 5.3 | Another process closes the browser after your submit | Wait | Reattach to `/c/A` | Resend | pass |

## 6. Out of scope for chatgpt-use (kept so the corpus is honest)

`ask --image` does upload images (png/jpg/jpeg/gif/webp) into the composer, and
that path is part of the contract. The cases below are about capabilities the
tool does not have: no generic file upload, no download, no attachment
bookkeeping across transports.

| # | Case | chatgpt-use |
|---|---|---|
| 6.1 | Attachment ordering across a multi-file upload | n/a — images upload one by one; there is no general multi-file upload |
| 6.2 | Byte integrity of uploaded/downloaded files | n/a — image bytes are the browser's to move; nothing is downloaded |
| 6.3 | Persistent message identity across transports | n/a — text in, text out; no envelope |

## 7. Browser/page recovery (decided by #32)

The turn did not fail — the *page* did. A chat that is still loading, a stale
tab, a limit that is not yours: the recovery has to get back to the pinned
conversation, and it has to get there without inventing a new one.

`src/chatgpt_use/adapters/browser/recovery.py` is the policy and
`domain.turn.observe` is the classification it decides on. Every case below is
decided offline, by a fake page, in `tests/python/test_turn_state_machine.py`
(the ladder end to end) and `tests/python/test_page_recovery.py` (each rung and
each bound).

| # | Precondition | Action | Required outcome | Forbidden outcome | chatgpt-use |
|---|---|---|---|---|---|
| 7.1 | Pinned `/c/A`; the page shows a temporary chat-loading limit with a visible Retry | The recovery runs | Retry is clicked once; the same pinned conversation becomes ready | A fresh chat; an unbounded retry loop | pass (`ChatLoadRecovery` presses the panel's own Retry once) |
| 7.2 | Pinned `/c/A`; the page shows the limit and no Retry control | The recovery runs | A bounded in-place reattach; the conversation id is still `/c/A` | A reload loop without a bound; a different conversation id | pass (`reopen_pinned`, bounded backoff, pinned only) |
| 7.3 | Pinned `/c/A`; the limit is still there after the retry | The recovery runs | One bounded navigation back to the pinned `/c/A` | Opening a fresh chat and continuing there | pass (the ladder stops; the turn fails as `page_blocked`) |
| 7.4 | The page shows an account-wide "Too many requests" | The recovery runs | A cooldown outcome, reported as a cooldown | Treating it as a chat-loading limit and retrying it | pass (the cooldown path, untouched by the page recovery) |
| 7.5 | The turn completed server-side; the tab still shows the old page | The recovery runs | Reattach, then recover the composer and the result | Reporting the turn as failed | pass (the record is asked first; the reply comes from it) |
| 7.6 | The turn is still open server-side; the DOM does not change | The recovery runs | Keep observing, with a heartbeat | A blind reload loop; a false timeout | pass (the record's open turn keeps the observation going) |
| 7.7 | The turn was submitted, or its fate is unknown; the tab or the process is gone | The recovery runs | Reconnect and observe | Resubmitting the prompt | pass (the prompt is never reinserted or resubmitted) |

## 8. Oversized prompt recovery (owned by #33)

The prompt was too long for the composer. Only *this* attempt's rejection is
evidence; everything else that looks similar is not.

| # | Precondition | Action | Required outcome | Forbidden outcome | chatgpt-use |
|---|---|---|---|---|---|
| 8.1 | The current attempt was rejected with the exact "The message you submitted was too long…" message | The recovery runs | Reduce the explicitly reducible context and retry | Reducing on a different error | pass — the context is reduced and one retry is made (`test_case_8_1_a_confirmed_rejection_reduces_the_context_and_retries`) |
| 8.2 | A similar-looking rejection belongs to a previous turn | The recovery runs | No reduction; the current attempt is untouched | Reducing because of a stale error | pass — a stale rejection reduces nothing (`test_case_8_2_a_stale_rejection_reduces_nothing`) |
| 8.3 | The assistant answered with a `max_tokens` response | The recovery runs | An incomplete assistant output | Reading it as an incoming prompt rejection | pass — `max_tokens` is an incomplete reply (`test_case_8_3_a_max_tokens_reply_is_not_a_prompt_rejection`) |
| 8.4 | The turn timed out, was cancelled, or the transport failed after the submit | The recovery runs | No reduction and no resend | Reducing and sending the prompt again | pass — a timeout, cancel or transport loss never resends (`test_case_8_4_a_timeout_cancel_or_transport_failure_never_resends`) |
| 8.5 | The required prompt is still larger than the accepted size after every reducible part is gone | The recovery runs | An actionable terminal error | Sending it anyway; looping the reduction | pass — a bounded schedule then a terminal error (`test_case_8_5_required_content_alone_too_large_is_an_actionable_terminal_error`) |
| 8.6 | The prompt holds multibyte text and structured required content | The recovery runs | Both survive the reduction intact | Cutting a multibyte character; dropping required content | pass — multibyte text and required content survive (`test_case_8_6_multibyte_text_and_required_content_survive_the_reduction`) |

## Running it

Every case above is a browser-state precondition plus a required outcome. To
run one against an implementation: put the browser into the precondition by
hand (close the tab, click the sidebar, delete the conversation, press Enter
twice), trigger the action, and check the outcome against the two columns.
Cases 3.x and 4.x are the ones worth automating first — their failure modes
are silent and return plausible wrong output. The Python port has automated
every case of sections 1–5.

## The executable copy

`docs/contract/failure-corpus.json` is this file, machine-readable: every case
with its `required`/`forbidden` outcome, plus whether it is decided by a test
and which test. It WAS generated from this file by `src/contract/corpus.rs`;
that generator went with the Rust tree, so the JSON is now maintained by hand
beside this file, and `tests/python/test_failure_corpus.py` is what keeps the
two from disagreeing — a case whose decider does not exist, or a case claiming
to be automated without a test, fails that test.

The cases that can be decided without a browser are tests today: every case of
sections 1–5 (1.1 through 5.3) is decided by a test in the Python tree, and
`tests/python/test_corpus_coverage.py` fails if a named test is missing. The
Rust reference decides a subset of them as well; both trees are listed in
`failure-corpus.json`. Section 6 is out of scope, and those cases say why they
cannot be decided offline. A case marked `"automated": false` is NOT verified —
it is listed so the corpus stays honest about what nobody has checked.

## Who decides a case

Every case names who decides it, and the name is checked, not trusted:

- `test` — the Rust test that decides the case today (the reference
  implementation).
- `python_test` — the test in the Python tree that decides the case, the way
  pytest addresses it (`tests/python/test_x.py::test_name`).
- `owner` — the issue that owns the case until a test decides it: `#32` and
  `#33` for the two recovery policies below.
- `reason` — why the case cannot be decided offline, for a case that has no
  test.

`tests/python/test_failure_corpus.py` is the gate: it checks that every case
has a decider or an owner, that a named Python test really exists, that the
owner is an issue the migration plan knows, and that this file and the JSON say
the same thing. `tests/python/test_corpus_coverage.py` is the other half: it
checks that every case the port owns — sections 1–5 — is decided by a test in
the Python tree, so an in-scope case cannot quietly lose its test.

Sections 7 and 8 are **not** decided yet — they are the specification #32 and
#33 have to satisfy, and the gate fails as soon as their implementation lands
without tests naming the cases. The two are gated separately: #32 landing
requires the cases of section 7, #33 landing the cases of section 8, and
neither obliges the other.

Sections 7 and 8 are the recovery policies the migration needs: 7 is the
browser/page recovery (#32), 8 is the oversized prompt recovery (#33). Their
rows are deliberately narrow: 7.4 keeps an account-wide rate limit out of the
chat-loading retry loop, 8.2 keeps a stale rejection from reducing the current
prompt, and 8.4 keeps a failed turn from being sent a second time. The
recovery code lands in #32 and #33; this file states what it has to do.