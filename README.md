# chatgpt-use

> Turn your **ChatGPT web subscription** into a coding-agent backend — **no API key, no Codex billing.**
> Built on [`chrome-use`](https://github.com/leeguooooo/chrome-use), same lineage as [`chatgpt-imagegen`](https://github.com/leeguooooo/chatgpt-imagegen) and [`cookie-use`](https://github.com/leeguooooo/cookie-use).

<p align="center"><em>🧪 Experimental · <strong>v0.1.0</strong>. Browser main line (ask · structured delegation · <code>--model pro</code> · handoff) is live-verified; install with <code>uv tool install chatgpt-use</code> below.</em></p>

![chatgpt-use](assets/hero.png)

Your Plus / Pro plan already includes a chat surface you've paid for. `chatgpt-use` drives that
**logged-in web conversation** through `chrome-use` — exactly the way `chatgpt-imagegen` drives image
generation — and wires it into your local machine. The result: a coding agent (Claude Code, Codex,
anything) can hand work to ChatGPT, and ChatGPT can read and edit your project files.

The web chat surface is **not the API** and **not the Codex-usage bucket**. So the work runs on quota
you've *already bought* — that's the whole point.

---

## Why this exists

| | API / `codex exec` | **chatgpt-use (web)** |
|---|---|---|
| Auth | `OPENAI_API_KEY` or Codex login | your normal browser login |
| Billing | per-token API spend / Codex-usage limit | **your flat monthly subscription** |
| File access | you build context plumbing | **`read_file` tool — no tunnel** |
| Setup | keys, env, gateways | `chrome-use` + a logged-in tab |

If you're already paying for ChatGPT Plus/Pro and *also* burning API credits or Codex-usage limits
from your coding agent, this closes the gap: route the cheap-and-already-paid work to the browser.

---

## Three modes

`chatgpt-use` is one engine — a `chrome-use`-driven **channel** to the ChatGPT web conversation (send a
message, wait for the reply, parse it) — exposed three ways depending on **who's the brain**.

### Mode 1 · 副手 / Sidekick — `chatgpt-use ask`

![sidekick](assets/mode1-sidekick.png)

**Your harness stays the brain.** Claude Code / Codex keeps planning and calling its own tools, and
delegates a single sub-task — reasoning, code generation, a review pass — to ChatGPT when it wants a
second brain. One round trip, no tool loop.

```bash
# one-shot: pipe context in, get an answer back
chatgpt-use ask "Review this diff for race conditions" --file src/server.rs

# or feed it whatever you already gathered
git diff | chatgpt-use ask "Explain what changed and what might break"

# attach screenshots or diagrams ChatGPT should look at
chatgpt-use ask "Why is this layout overflowing?" --image shot.png --no-stdin
```

- The **caller** decides what context to send — `chatgpt-use` just relays it and returns ChatGPT's text.
- **stdin** is context when it is piped (it goes after any `--file`, before the prompt). By default
  the first byte (or EOF) must arrive within 5 seconds and EOF within 60, so an agent harness that
  leaves a pipe open cannot hang the run; past either deadline the ask fails as `not_submitted`
  instead of being sent without its context. `--stdin` waits for stdin however long it takes,
  `--no-stdin` never reads it. Over 512 KiB also fails before anything is sent.
  **Changed in 0.0.8:** `ask` used to ignore stdin. A caller that leaves an unused pipe open, or
  runs `ask` inside a `while read` loop (where it would now drain the loop's input), should pass
  `--no-stdin`.
- `--image <path>` (repeatable, up to 10; png, jpg, jpeg, gif, webp) uploads the file into the
  composer as an attachment, so ChatGPT sees the image itself rather than its bytes. Paths are
  checked before anything is claimed or sent, and the turn waits until every upload has finished;
  an upload that fails or stalls fails the ask as not sent. Plain ask mode only. `agent-mcp`'s
  `ask` tool takes the same as `images`.
- `--json` prints one envelope instead of text — `{"status":"completed","result":{"text":…},
  "conversation_id":…,"request_id":…}` or a failure with `error` — using the statuses and exit
  codes below. Without `--json` the reply is plain text and any failure exits 1.
- ChatGPT does **not** touch your machine in this mode.
- Borrows the web-driving practices proven in
  [`chatgpt-imagegen`](https://github.com/leeguooooo/chatgpt-imagegen): profile auto-detection
  (`relay` → logged-in profile), composer polling, rate-limit-dialog detection, in-page
  authenticated `fetch`, and conversation filing under a ChatGPT **Project**.

#### Structured output — `ask --output-schema`

For a caller that parses the answer (a PR-review service, a CI step), pass a JSON Schema. The
reply is validated locally, and stdout carries **one JSON line**, whatever happened:

```bash
chatgpt-use ask "Review this diff" --file diff.patch --output-schema review.schema.json
```

| `status` | meaning | exit |
|---|---|---|
| `completed` | `result` is present and validated against your schema | 0 |
| `schema_violation` | valid JSON, wrong shape; `errors[]` carries `{path, message}`, plus `raw` | 3 |
| `unparseable` | no parseable JSON in the reply (prose, truncated output); `raw` has the text | 4 |
| `incomplete` | the prompt was sent but no complete reply arrived | 5 |
| `unavailable` | throttled, signed out, wedged session, or a blocking dialog (its text is quoted) | 6 |
| `failed` | failed before anything was sent (e.g. a context file would not read) | 1 |
| `schema_error` | your schema would not load or compile; nothing was sent | 8 |
| `busy` | another run holds the ChatGPT window and you passed `--busy fail` | 7 |
| `duplicate` | the `--request-id` already names a request that may have been sent | 9 |
| `submission_unknown` | `resume`: no conversation on record to attach to; not resent | 10 |
| `cancelled` | the request was cancelled, and that is confirmed | 11 |
| `cancel_requested` | stop was pressed but not confirmed; it may still be generating | 12 |

The same envelope comes from plain `ask --json`, with `result: {"text": …}` instead of a validated
value; `schema_violation`, `unparseable` and `schema_error` only arise with a schema.

A reply that was stopped or cut off at the length limit is `incomplete`, never `completed`. The
conversation record marks such a turn as closed, just like a finished one, and only
`finish_details` tells them apart. Failures carry `error: {kind, message, submitted}`. `submitted` is `no`, `yes` or `unknown`.
`unknown` means Enter was pressed but no receipt appeared, so a retry could post the prompt
twice. A cancelled turn says what is known: `no` when the prompt never went out, `yes` when the
submit was confirmed, `unknown` when it cannot be told — a cancel never turns a known state into
an unknown one. No failure is ever reported as `completed` with an empty result. A reply that fails
validation is **not** repaired with a follow-up turn: that would be another paid turn you did not
ask for, so the decision to retry stays with the caller. Schemas must be self-contained, because
a remote `$ref` is not fetched.

#### Named conversations — `--conversation`

Use `--conversation <NAME>` to keep several `ask` invocations on the same ChatGPT
conversation:

```bash
chatgpt-use ask --conversation code-review "Review the architecture"
chatgpt-use ask --conversation code-review "Now inspect the error handling"
chatgpt-use ask --conversation code-review "Suggest the smallest fix"
```

The name is a local alias stored under `~/.chatgpt-use/conversations/<NAME>.json`; the file
contains the ChatGPT `conversation_id`. On first use chatgpt-use creates a new conversation and
persists its id as soon as it becomes available. Later invocations reopen that conversation,
including after CLI restarts. Different names map to independent conversations. Omit
`--conversation` to keep the current one-shot behavior.

`--conversation` names the ChatGPT conversation. It is distinct from `--session`, which selects a
Chrome/chrome-use session (tab). Named conversations still follow the same global ChatGPT surface
lock: they do not permit parallel ChatGPT turns.

#### Closing the tab afterwards — `--close-tab`

Chrome keeps the ChatGPT tab alive and its memory with it. `ask`, `run`, `review`, `work` and
`refresh` accept `--close-tab`, which closes the tab once the work is done:

```bash
chatgpt-use ask --close-tab "Review the architecture"
```

The flag is opt-in and off by default. With it, the run drives a chrome-use session of its own
(`chatgpt-use-<random>`), so the tab is provably ours: only tabs this run created are closed, by
handle, and only after chrome-use confirms the tab is gone. A tab you opened yourself is never
touched — so `--close-tab` cannot be combined with `--session`, and a shared session is never
closed, and never swept: a session another process may be using is not the run's to close.
`serve` closes its tab when the server shuts down, not before.

The details of the ownership rules and of what the close does *not* do are in
[`docs/browser-ownership.md`](docs/browser-ownership.md).

#### Request receipts — `--request-id`, `status`, `--busy`

A caller that might lose track of a request (a timeout, a crash, a kill) should name it:

```bash
chatgpt-use ask "Review this diff" --file diff.patch --output-schema review.schema.json \
  --request-id pr-42-head-9f3c --busy fail
chatgpt-use status pr-42-head-9f3c   # never touches the browser
```

- A receipt at `~/.chatgpt-use/requests/<id>.json` is written **before** anything is sent. It
  moves to `submitted` once the prompt is on the server, picks up the `conversation_id` as soon
  as ChatGPT assigns one, and records the outcome.
- **An id is never sent twice** if its request may have reached ChatGPT; that returns
  `duplicate`. The only id that may be reused is one whose receipt proves nothing was sent
  (`failed` with `submitted: no`).
- `status` reports `running` while the owning process is alive. If the owner died, it reports
  `detached` when the prompt was on the server, and `submission_unknown` when it can't tell.
  Neither of those is permission to resend.
- `--busy fail` returns `busy` immediately instead of queueing behind another run of the shared
  window. The default is to wait — but only for as long as the request's own `--timeout` budget:
  when that runs out the request gives up with `busy` and the name of the holder. The lock file is
  never deleted by hand; the OS releases the lock when the holder's process ends, however it ends.
- `cancel <id>` stops that request's generation. If the owner is alive, it is sent SIGTERM and
  presses stop in its own tab, which only ever shows its own pinned conversation. If the owner is
  gone, `cancel` attaches to the recorded conversation and stops that one. The possible results:
  - `cancelled`: confirmed, either because nothing had been sent yet, or because the
    conversation record shows the reply stopped (`finish_details.type: "interrupted"`);
  - `cancel_requested`: stop was pressed but the record hasn't confirmed it;
  - `already_finished`: the reply finished first;
  - `unknown`.

  With `--request-id`, SIGTERM or Ctrl-C does the same, and a second signal exits at once.
- `resume <id>` picks up a request whose caller lost it. It waits for the reply on the server
  record, without sending anything, and prints the same envelope (`--output-schema` works here
  too). It refuses a request whose owner is still running (`busy`). A request with no recorded
  conversation (sent, or maybe sent, before ChatGPT assigned one) is `submission_unknown`: there
  is nothing to attach to, and it is never resent.

#### Hangs, timeouts and the shared window

The shared window is one tab and one account, so a run that hangs must not be able to hold the
others hostage. Three rules keep that true:

- **Every `chrome-use` call has a real deadline.** When it passes, the CLI is asked to stop
  (SIGTERM), gets a short grace period, and is then killed; the turn fails with the error kind
  `timeout`, which is distinct from an ordinary chrome-use failure. A child that ended on its own
  keeps the exit code it ended with — it is not killed afterwards, which would report the signal
  instead. A wedged chrome-use can no
  longer hold the turn open indefinitely. The cleanup itself is bounded too: both listings of the
  processes run under a deadline of their own — the walk of `/proc` and the `ps` fallback — and
  there is one walk of `/proc` at a time, so a stuck listing cannot keep the call from ever
  reaching the
  kill. The signal is sent by the kernel itself — no `kill` program is started, and every wait for
  a process to end is bounded, so nothing in the cleanup can hang.
- **Only that call's own processes are killed.** The shared Chrome, the browser daemon and other
  sessions' tabs are never signalled: the kill list is the call's own process tree and its own
  process group, with browsers and detached daemons excluded — and what is excluded takes its own
  helpers with it, because the daemon's helpers belong to the daemon. The list is looked at again
  while the child is given its grace period, so a child that keeps spawning does not leave helpers
  behind; the helpers keep that grace period even when the child they belong to is already gone. Before a signal goes out, the process behind the pid is checked again — a pid that was
  recycled in the meantime belongs to somebody else and is left alone. On Linux the signal itself
  goes through a handle to that exact process (a pidfd), so a pid that was recycled cannot be hit
  even in the moment between the check and the signal. The handle to the child itself is taken the
  moment it is spawned, so its number cannot be handed to somebody else while the call runs, and
  the tree below the child is walked only while the child is confirmed to be ours — the process
  group it leads is ours in any case, because the kernel keeps that number reserved while the
  group lives. Whether a process is gone is decided the
  same way: only the kernel saying "no such process" is proof of death — a process that a listing
  did not show is not taken for one that ended, and it still gets a final attempt at being
  stopped. The tree of the child is only walked while the child is confirmed to be ours: a handle
  that does not answer says neither that the child is alive nor that it is gone, so the identity
  is looked at instead — and an identity that cannot be confirmed never authorises the walk, since
  a tree that belongs to somebody else must not be killed. This is a Linux-only program: the process
  group is the mechanism, and there is no second platform path.
- **The wait for the window is bounded.** A queued request waits at most its `--timeout` budget
  and then gives up with `busy`; when the holder's process ends — normally, by timeout, or killed
  outright — the OS releases the lock and the next request runs.

### Mode 2 · 大脑 / Brain — `chatgpt-use run`

![brain](assets/mode2-brain.png)

**ChatGPT is the brain; your machine is the hands.** A local agent loop — the same shape as Codex or
Claude Code — but the model is your web subscription:

1. `chatgpt-use` seeds the conversation with a **system prompt that defines a tool protocol**.
2. ChatGPT replies with a structured **tool call** (a JSON object; the parser scans the rendered
   reply for it, so a bare one-liner or a code block both work).
3. The local harness **executes that tool** (`read_file`, `write_file`, `bash`, `grep`, `list_dir`, …)
   and feeds the observation back into the chat.
4. Loop until ChatGPT declares the task done.

```bash
chatgpt-use run "Add a --json flag to the status command and update the tests"
```

**This is why goal "let ChatGPT read my files" needs no tunnel and no exposed file server.** File
access *is* the `read_file` / `grep` tools: the local harness reads the bytes and hands them into the
conversation. ChatGPT never reaches back to your machine — it just asks, and the hands obey. It also
works on a **Free** ChatGPT plan, unlike `work`, whose custom MCP app needs a paid one.

Every tool result becomes message text, so results are bounded: `read_file` returns a large file in
windows of 600 lines (≤ 30 000 characters) with the offset to read on, and any other result is cut
at 20 000 characters with a note on how to narrow it.

#### Code review — `chatgpt-use review`

A diff alone cannot show a bug; confirming one means reading the callers, definitions and tests
around it. `review` hands ChatGPT the change since `--base` as a starting point and lets it choose
what else to read:

```bash
chatgpt-use review                       # the branch + uncommitted work, against main
chatgpt-use review --base origin/main --focus "the cancel path" --max-steps 30
```

It runs in a throwaway `git worktree` of HEAD with your uncommitted and untracked files copied in,
with read-only tools only (`git_diff`, `grep`, windowed `read_file`, …; no shell), so it cannot
change your checkout. The report lists
verified issues with file:line, a failure scenario and a fix. Each tool round is one ChatGPT
message; `--max-steps` (default 20) caps the cost. `--keep` leaves the worktree for a look.

Two reviews of one PR can share one ChatGPT conversation: `--conversation NAME` remembers the
conversation id under `~/.chatgpt-use/conversations/`, and `--chat-title` gives it a visible title
(`#3373`) through the page's own UI. To see the exact first message before anything is sent, add
`--dry-run`: it prints that message alone on stdout (diagnostics on stderr), so
`chatgpt-use review --dry-run > prompt.txt` gives you the payload to read — no browser, no chat,
no tool runs.

### Mode 3 · 替身 / Drop-in model — `chatgpt-use serve`

![drop-in](assets/mode3-dropin.png)

**Claude Code stays exactly as it is — its agent loop, its tools, its UX — but the model behind it is
secretly ChatGPT.** `chatgpt-use serve` exposes a local **Anthropic-compatible endpoint**
(`/v1/messages`, streaming). Point Claude Code at it:

```bash
chatgpt-use serve --port 8787 &
ANTHROPIC_BASE_URL=http://127.0.0.1:8787 ANTHROPIC_AUTH_TOKEN=whatever claude
```

Now every model call Claude Code makes — the thing that *spends Anthropic model tokens* — is
intercepted, translated into a prompt, driven through your ChatGPT web subscription, and translated
back into Anthropic's response shape (**including `tool_use` blocks**, so Claude Code's own tools keep
working). Claude Code never knows its brain was swapped.

- **No model tokens.** Claude Code's loop runs locally and free; the tokens it would have billed are
  served by your flat subscription instead.
- Reuses Mode 2's **text tool-call protocol + parser** — but instead of running our own loop, it
  re-encodes ChatGPT's tool calls as Anthropic `tool_use` blocks and hands them back to Claude Code,
  which runs its own tools.
- The most ambitious and most fragile mode (see caveats): Claude Code's prompts are large, tool-call
  fidelity over a text protocol is imperfect, and the web surface rate-limits. **Experimental².**

**What the endpoint serves is a subset of the Anthropic API, not the API.** It is an adapter over a
browser chat: the sampling controls Anthropic defines (`max_tokens`, `temperature`, `top_p`, `top_k`,
`stop_sequences`, `metadata`, `thinking`, `tool_choice`) are accepted and ignored — nothing behind a
browser chat can honour them, and the contract says why, field by field. What it *does* serve is
`POST /v1/messages` (streaming or not), text and `tool_use` blocks, `tool_result` inputs, and
`GET /v1/models`; the `usage` fields are always zero, because the browser channel does not meter
tokens.

Two things are worth knowing before you point a client at it:

- **`stream: true` is buffered SSE, not incremental streaming.** The browser channel returns a
  *finished* reply, so the endpoint emits the correct event sequence in the correct order, all at
  once, once the reply exists. A client that waits for `message_start` before showing anything will
  see no progress until the whole turn is done.
- **One ChatGPT turn runs at a time, globally.** A second request queues for the same cross-process
  lock `ask` uses, so two prompts never interleave into one chat.

The wire contract itself — every field, every refusal, every event — is
[`docs/contract/contract.json`](docs/contract/contract.json) → `serve.endpoint`. It is the source of
truth, and `tests/python/test_http_protocol.py` checks the endpoint against it; where the Python
port is stricter than the reference it was ported from, `docs/contract/BASELINE.md` says so.

**The endpoint binds to loopback by default, and refuses to leave it without a token.** Anything that
can reach the port can spend your ChatGPT account, so binding beyond this machine needs `--token`, and
the endpoint will not start otherwise:

```bash
# the secret goes in the environment, not in argv — every process on the machine can read argv
export CHATGPT_USE_SERVE_TOKEN="$(head -c 32 /dev/urandom | base64)"
chatgpt-use serve --host 0.0.0.0
# callers then send:  Authorization: Bearer $CHATGPT_USE_SERVE_TOKEN
# --token still works and wins over the environment:
#   chatgpt-use serve --host 0.0.0.0 --token "$CHATGPT_USE_SERVE_TOKEN"
```

Anthropic clients already send `ANTHROPIC_AUTH_TOKEN` as a Bearer token, so Claude Code needs no
extra flag. On loopback no token is required.

All three modes share one engine: **Mode 1** is Mode 2 with tools off; **Mode 3** is Mode 2's tool
protocol re-dressed as an Anthropic API so an *existing* harness can wear ChatGPT as its model.

---

## Use it from any agent

One contract for every harness: the CLI's `--json` envelope, and the same envelope from a
caller-facing MCP server. Any agent that can run a shell command can use the first; any MCP client
can use the second.

**From a shell** (works everywhere):

```bash
chatgpt-use ask --json --request-id review-42 "Review this diff" < change.patch
chatgpt-use status review-42      # never touches the browser
chatgpt-use resume review-42      # lost the call? wait for its reply without resending
chatgpt-use cancel review-42
```

**As an MCP server** — `chatgpt-use agent-mcp` speaks MCP over stdio and offers four tools, `ask`,
`status`, `resume` and `cancel`, returning the same envelope as `structuredContent`. It exposes no
file or shell tools (that is `chatgpt-use mcp`, which ChatGPT calls). One ask runs at a time; a
second returns `busy` at once, and `status`/`cancel` answer while an ask runs. Cancelling one
request stops only that request, never the server. While an ask runs it sends a progress
notification every 15 s to clients that ask for them.

A ChatGPT turn can take several minutes. Two limits apply, and both must allow it: the server's own
`--timeout` per turn (default 300 s, or a tool call's `timeout_secs`), and the agent's timeout for
a tool call. Raise the server's, then set the agent's a little higher, so the server always answers
first with a proper `incomplete` envelope instead of the agent cutting the call off. For 15-minute
turns:

| Agent | Register | Tool-call timeout |
|---|---|---|
| Claude Code | `claude mcp add chatgpt-use -- chatgpt-use agent-mcp --timeout 900` | set `MCP_TOOL_TIMEOUT=960000` (ms) if calls are cut off |
| Codex | `codex mcp add chatgpt-use -- chatgpt-use agent-mcp --timeout 900` | `tool_timeout_sec = 960` under `[mcp_servers.chatgpt-use]` in `~/.codex/config.toml` (default 300 s) |
| Pi ≥ 0.99 | `pi mcp add chatgpt-use -- chatgpt-use agent-mcp --timeout 900` | the 60 s default is reset by the server's progress notifications; or set `"timeout": 960` in `~/.pi/agent/mcp.json` |

With the default `--timeout 300`, raising only the agent's limit buys nothing: the turn still ends
at 300 s.

Pi gained built-in MCP in 0.99.0 ([docs](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/mcp.md));
older Pi can use the CLI through the skill below. Defaults for every ask (`--model`, `--project`,
`--timeout`, `--profile`, `--session`) can be passed after `agent-mcp`; a tool call may override
model, project and timeout.

**The skill** — `SKILL.md` follows the [Agent Skills](https://agentskills.io/specification) format,
so the same file serves Claude Code, Codex and Pi (which also reads `~/.agents/skills/`):
`npx skills add gazon1/chatgpt-use`.

What has been checked, offline and without asking ChatGPT anything: Claude Code (`claude mcp list` →
Connected) and Pi 1.0.1 (`pi mcp list` → connected, 4 tools) both start the server and complete the
MCP handshake; Codex 0.160 accepts the configuration, `tool_timeout_sec` included, but has no
offline command that connects, so its handshake is unverified. A real ask through any of them has
not been run here.

## How it works

```
  ┌─────────────────────────────────────────────────────────────────┐
  │  chatgpt-use  (CLI)                                              │
  │                                                                  │
  │   task ─▶ system prompt + tool protocol                          │
  │              │                                                   │
  │              ▼                                                   │
  │      ┌───────────────┐   eval/send/poll   ┌──────────────────┐   │
  │      │  agent loop   │ ─────────────────▶ │  chrome-use      │   │
  │      │  + tool exec  │ ◀───────────────── │  (logged-in tab) │   │
  │      └───────────────┘   parsed reply     └────────┬─────────┘   │
  │              │                                     │             │
  │     read_file/write_file/bash/grep         ChatGPT web chat      │
  │              ▼                              (your subscription)  │
  │        your project files                                       │
  └─────────────────────────────────────────────────────────────────┘
```

Everything page-side goes through `chrome-use eval <js>` (run JS in the page, get JSON back). Sending
a prompt = fill `#prompt-textarea` + insert text + submit.

That was once the whole design, and the parts that are gone are worth naming, because each was
removed after it produced a wrong answer rather than an error:

- **"Reply done" is no longer "the page stopped changing."** DOM quiescence is an inference, and it
  was wrong in both directions — a mid-stream pause read as an ending, and a completed reply read as
  a 240s timeout while the page had simply stopped rendering. The turn is finished when the server
  says `end_turn`, which is a fact.
- **The reply no longer comes from the page.** `innerText` is *rendered* markdown: `**bold**` arrives
  as `bold`, and a ` ```json ` fence is not there at all — which is exactly why the tool-call parser
  could never match one. Measured on one 600-word reply, scraping lost 87 characters of syntax.
  Replies now come from the conversation record.
- **Text is no longer typed.** A newline handed to `keyboard type` is an Enter, i.e. a *submit*, so
  every multi-line prompt was being chopped at each `\n` and fired off as that many separate chat
  messages. The model was answering fragments, which for a long time was misread as the model
  refusing the protocol.

## When the surface misbehaves

ChatGPT's web app is not an API and does break — during one day of development its project pages
rendered nothing but a "Try again" button account-wide, and its streaming wedged so the stop control
never cleared. None of that is a reason for this tool to stop working, because in every one of those
cases the *model* was fine and only the *page* was broken. So each failure has a way through rather
than an error message:

| when | instead of failing |
|---|---|
| the page never reports the turn finished | ask the server; take the reply from the conversation record |
| the page wedges mid-generation and the composer locks | reload the pinned conversation to free it |
| the project page won't render | the run stops before anything is sent — a project that cannot be opened is a failure, not a quiet plain chat |
| the account is throttled | back off inside the deadline (20s / 45s / 90s) and keep asking the server — a turn that finished during the throttle is returned, not lost — then hold new runs back for a cooldown (see Request economy) |
| the tab is closed or navigated away | reattach by conversation id; before the first turn has an id, start a fresh chat |

The rule underneath all of them: **the record is authoritative, the page is a keyboard.** When the
keyboard locks up, reset it; do not ask it what happened.

## Request economy

chatgpt.com throttles on **requests**, not messages — its own wording is "You're making requests too
quickly. We've temporarily limited access to your conversations". So the number of HTTP calls per run
decides how long the tool keeps working, and it is worth counting.

A full navigation to `https://chatgpt.com/` costs **45 backend-api requests**: the SPA cold-boots and
re-fetches every project's metadata and conversation list separately (18 of the 45, on an account
with nine projects). The app's own client-side routes do the same jobs for far less.

| action | requests |
|---|---|
| navigate to `chatgpt.com` | 45 |
| the app's own "New chat" | 1 |
| a sidebar link to an existing conversation | 9 |

So connecting reuses the open tab instead of reloading it, reattaching clicks the sidebar link, the
bearer token is fetched once per five minutes rather than per call, and a project's id is remembered
in `~/.chatgpt-use/projects.json` rather than re-listing every project each run. Per-invocation cost
went from roughly 90 requests to single digits.

That file also remembers the projects **this tool created**, so a second project with the same name
is never made by accident: a page that does not show a project the tool once created leaves the
name alone -- it says it cannot confirm the project, and it does not create another one. If you
deleted such a project in ChatGPT yourself, the note is the only thing still holding the name:
remove its entry from the `created` section of `~/.chatgpt-use/projects.json` and the name is free
again. The tool never removes that entry on its own -- a list of projects that shows what it showed
before the creation is not a proof that the project is gone.

Once the throttle does trip, the cheapest request is the one not made:

- **Account-wide cooldown.** A "Too many requests" hit writes `~/.chatgpt-use/throttle.json`, and
  every run on the machine (`ask`, `run`, `serve`, a `serve` turn already connected) refuses with
  `rate_limited` until it expires, without touching the browser. 5 min after the first hit, 15 and
  then 30 min for repeats within the hour. `CHATGPT_USE_IGNORE_COOLDOWN=1` goes anyway.
- **Pace warning.** Page loads and sent prompts are logged to the ledger. Past 15 page loads or 40
  prompts in an hour, each new one prints a warning to stderr. It never blocks: ChatGPT publishes no
  quota. Tune with `CHATGPT_USE_WARN_LOADS_PER_HOUR` / `CHATGPT_USE_WARN_SENDS_PER_HOUR` (`0` turns
  a warning off).

---

## Target architecture: dual-channel by model tier

Live testing + studying three mature projects (see below) converged on one design rule:
**don't make web ChatGPT role-play tools — route by what each model tier can actually do.**
Full write-up: [`docs/architecture.html`](docs/architecture.html).

Failure semantics (conversation identity, reconnect mid-generation, ambiguous submit, completion observation, cross-process contention), specified as browser-state → required outcome so other implementations can run them too: [`docs/failure-semantics-corpus.md`](docs/failure-semantics-corpus.md).

![plan, then hand off](assets/planner-executor.png)

```
                         chatgpt-use (local daemon)
                                    │
        ┌───────────────────────────┼────────────────────────────┐
        │                           │                            │
   browser channel             MCP channel                  executor
   (chrome-use)                (local server +              handoff
        │                       public tunnel)                   │
        ▼                           ▼                            ▼
  GPT-5.5 **Pro**            GPT-5.5 Instant/Thinking     Codex / Claude Code
  planner / reviewer         native tool-calling          run the plan locally
  (NO Apps/MCP on Pro →      (real MCP tools, no
   browser is the only       role-play wall)
   way to reach Pro)
```

![two lanes by model](assets/two-lanes.png)

- **Pro can't use Apps/MCP** (confirmed: OpenAI Help Center — *"Apps … are not available with Pro"*).
  So Pro is reachable **only** through the browser channel, and is best used as a **planner/reviewer**
  that returns a **structured delegation packet**, not as an autonomous file-editor.
- **Regular GPT-5.5** *can* call native MCP tools — so genuine tool autonomy belongs on an **MCP
  channel** (a local server exposed via a public tunnel, since ChatGPT runs in the cloud and can't
  reach `localhost`), not on a faked browser text-protocol.
- **Execution stays local.** The planner emits a typed packet
  (`{goal, plan[], risks, tests, acceptance, do_not_do, verdict: proceed|revise|blocked}`); the
  executor (Codex / Claude Code) only consumes packets — web ChatGPT never edits files directly.
- **The value is rate-limit arbitrage:** your ChatGPT subscription quota is separate from the
  Codex/API bucket, so a Pro plan's planning power becomes "free" executor-adjacent capacity.

This is the **target**; the three modes below are the building blocks we're growing toward it.

## Prior art we're borrowing from

| Project | What we take |
|---|---|
| [`ChesterRa/cccc`](https://github.com/ChesterRa/cccc) (930★) | dual-transport (browser **push** + MCP **pull**); append-only `ledger.jsonl` + single-writer daemon + stateless frontends; actor-bound token (hash-stored); `bootstrap` recovery packet. Also the source of the hard "Pro can't use MCP connectors" finding. |
| [`tt-a1i/hive`](https://github.com/tt-a1i/hive) (369★) | `<xml-system-reminder>` anchor tags placed at message **tail** (survive `/compact`); `PROTOCOL.md` fallback anchor; `tasks.md` task graph; session-resume by reading CLI rollout files. |
| [`RPG-478/codex-chatgpt-bridge`](https://github.com/RPG-478/codex-chatgpt-bridge) | the planner-executor split done right: **delegation-packet** prompts (sender = a machine, not a human), **mode-typed** (`plan`/`review`/`debug`/`research`), strict `verdict: proceed\|revise\|blocked` schema with **fail-fast** parsing; same stable-reply detection we already use. |

---

## The honest caveats

This is a clever hack on a surface that was never meant to be an API. We're upfront about it:

- **No native function-calling on the browser surface.** The web chat has no tool-call API (that's
  API-only), so Mode 2 defines a **text protocol** in the system prompt.

  This caveat used to say the model *refuses* the text protocol — that live testing across three
  framings "all got refused", so we shouldn't fight it. **That was a misdiagnosis, and it's now
  fixed.** The model was never refusing; two transport bugs meant it never got a fair hearing:

  1. a newline typed into the composer is a **submit**, so the multi-line system prompt was shredded
     into one chat message per line and ChatGPT only ever saw fragments of the protocol;
  2. the reply parser only matched a literal ` ```json ` fence, which the **rendered** text we scrape
     can never contain — so any tool call it *did* emit was misread as a plain-text final answer and
     the loop exited on turn one.

  With both fixed, turn 1 emits a tool call on its own (no priming nudge needed) and the loop runs to
  a correct answer. Still: this is a text protocol over a chat surface, not native function-calling —
  expect the occasional malformed turn. Native tool-calling remains better on the **MCP channel**
  (regular GPT-5.5) when it's available to you.

  Replies now come from the **conversation record**, not the rendered page, which removes the class
  of bug above at the source. Rendered text is lossy: `**bold**` reaches `innerText` as `bold`, and a
  ` ```json ` fence simply isn't there. Measured on one 600-word reply, scraping lost 87 characters
  of markdown against the record. We ask the server (`GET /backend-api/conversation/<id>`, walking
  `current_node`'s parent chain) and fall back to scraping only for the turn-one window before a
  conversation id exists.
- **Pro is browser-only, and the picker it lives in keeps moving.** **Pro** — the strongest planner —
  cannot use Apps/MCP, so it's reachable only through the browser channel, and the closed loop
  (`work`) must stay on a non-Pro level to keep its connector tools. `--model` is live-verified
  again (2026-09-10), but it has broken twice now for the same reason, so it's worth saying what the
  control actually is:

  - The picker **button's text is not stable and is never matched on**. One account, three weeks:
    `Instant`, then `5.6 SolLight`, then `6Pro` — plus `Thinking effort` while its own menu is open.
    Those are `shortLabel`s from a model catalogue that changes with the line-up. We find the button
    structurally instead: the one `aria-haspopup="menu"` button sharing the composer toolbar row with
    the "+" button.
  - The five effort levels are **no longer menu items**. They're a slider (`aria-valuenow` 0–4 →
    instant / medium / high / extra high / pro) driven with arrow keys, so selection is verified on
    the **index**, which is stable, never on the rendered name, which isn't. Model *family*
    (`Latest`, `GPT-5.5`, …) is a separate axis and `--model` accepts those names too.
  - If the control changes again, `--model` **errors out** instead of silently running on the account
    default. That silent fallback is the dangerous failure: it makes `work` lose every connector tool
    and then look like a model that just won't use its tools. Run without `--model` to accept
    whatever the account is set to.
- **A broken ChatGPT page stops the run, and says so.** ChatGPT's *project* page has been observed
  failing account-wide for hours — every project rendering only a "Try again" button — while the rest
  of the app worked. `--project` does not fall back to a plain chat any more: a project that cannot be
  opened, found or created through the UI ends the run **before the prompt is sent**, with the run
  reported as not submitted. There is no plain-chat fallback to promise you anymore — the run either
  happens in the project you asked for, or it does not happen at all.
- **A named conversation keeps its project.** `--conversation` continues a context; it is not a way to
  open a URL that happens to be known. When the conversation is reopened, the project you asked for is
  checked against the page — through the page's own breadcrumb, not through any link that happens
  to be on it — before anything is sent: if the conversation has been moved elsewhere, or is
  no longer in any project, the run stops with nothing submitted. The conversation is **not** moved
  automatically to put it back — that would be a different contract. With an empty `--project`, no
  project is required and nothing is checked.
- **Connector goes stale on `mcp` restart.** ChatGPT caches `tools/list`, so after you restart the
  server it may not see the tools until a manual Refresh. `chatgpt-use refresh` automates that click
  (live-verified against the settings UI); the closed loop is otherwise hands-off.
- **Instant tool-calling is run-to-run flaky.** On the connector, ChatGPT-Instant sometimes hedges
  instead of calling a tool. `work` sends the task once and reports a thin or hedging reply as
  `incomplete` — it does not send the task again on the strength of a summary, because a thin
  summary does not prove that the tools did not run. `--loop` (with `--max-turns`) continues a task
  across turns.
- **One window, one turn at a time.** The web surface is concurrency-1: a single logged-in tab, and an
  account that rate-limits per account rather than per tab. Two things enforce that:

  - Every run reuses the same chrome-use session, **`chatgpt-web`**, so there is one ChatGPT window
    rather than one per invocation. Pass `--session` only when you deliberately want a separate tab.
    Beyond tidiness: ChatGPT pushes toasts into *every* open chatgpt.com tab, so a second window can
    let a document-wide read pick up a sibling tab's content.
  - Runs queue across processes on an advisory lock at **`~/.chatgpt-web.lock`** — deliberately not
    under `~/.chatgpt-use/`, because [`chatgpt-imagegen`](https://github.com/leeguooooo/chatgpt-imagegen)
    drives the same surface and both tools must agree on one path. A waiter names who it is waiting
    for: `waiting for chatgpt-imagegen (pid 4321) to finish with ChatGPT…`.

  The lock covers a whole channel — connect through close — not one turn, so a multi-turn `run`/`work`
  holds the surface for its duration. Per-turn was enough while each process opened its own tab; once
  they share one window, `connect` itself is destructive, because it navigates that tab to a new chat.
  (This README used to claim cross-process queueing already existed. It didn't: two processes sharing
  a session interleaved inside one composer and merged their prompts.)
- **It's slower than the API.** You're waiting on a browser rendering a chat. Fine for offloading;
  not for tight latency loops.
- **Mode 3 is the deep end.** A full chat harness's traffic squeezed through a browser chat box: slow,
  occasionally wrong, and only as good as the tool-call translation. It's a proof-of-concept of "free
  Claude Code", not a daily driver — yet.
- **ToS — read this.** OpenAI's Terms prohibit programmatically extracting Output and bypassing rate
  limits. So the honest positioning is **not** "web ChatGPT as a free API." It's: *"use your own
  logged-in ChatGPT (esp. Pro) as a high-quality planner/reviewer in a local coding workflow; execution
  stays with Codex / Claude Code / local tools."* Stay within your plan's terms; this is a personal
  productivity bridge, not a resale/automation-at-scale tool.
- **Linux only** — the platform the classifiers claim and CI tests. The shell tool is POSIX `sh`
  and the process handling is Linux's process groups, so other platforms are not supported.

---

## Install

`chatgpt-use` ships as a Python package on PyPI and is managed with [uv](https://docs.astral.sh/uv/).

**Requirements:** Linux and Python 3.12 — the platform and the version the package is
tested on, and the ones the classifiers claim.

**Ephemeral — nothing gets installed.** `uvx` runs the command in a throwaway environment:

```bash
uvx chatgpt-use --help
uvx chatgpt-use@0.1.0 --help     # a pinned version
```

**Persistent — the command lives on your `PATH`.** `uv tool install` puts it in uv's tool directory,
where every later shell finds it:

```bash
uv tool install chatgpt-use
chatgpt-use --help
```

uv's tool directory is not on `PATH` out of the box. Add it once:

```bash
uv tool update-shell      # writes the path into your shell profile
```

then open a new shell (or reload the profile). `uv tool dir --bin` prints the directory if you
prefer to set `PATH` yourself.

**Upgrade, pin, uninstall:**

```bash
uv tool upgrade chatgpt-use                                    # the newest release
uv tool install chatgpt-use==0.1.0                             # pin at install time
uv tool uninstall chatgpt-use                                  # remove it
```

`pipx install chatgpt-use` works too, if pipx is what you already use.

**Migrating from the old binary install?** The GitHub Release binaries and their `install.sh` /
`install.ps1` installers are gone — PyPI is the release channel now. Install the package with
`uv tool install chatgpt-use` and delete the old binary from `PATH`, or it will shadow the new
command.

`chatgpt-use` **requires `chrome-use`** on `PATH`. If it's missing:

```bash
curl -fsSL https://raw.githubusercontent.com/leeguooooo/chrome-use/main/install.sh | sh
```

Then make sure you have a Chrome profile logged in to chatgpt.com (or connect your live Chrome via
`chrome-use extension connect`).

### Upgrade

```bash
chatgpt-use upgrade            # install the latest release, refresh the skill
chatgpt-use upgrade --check    # only report: chatgpt-use 0.1.0 -> 0.1.1
chatgpt-use upgrade --json     # the same as JSON
```

`upgrade` reads the latest published version from PyPI and reinstalls through the route you used —
`uv tool upgrade chatgpt-use` for a uv tool install, `pipx upgrade chatgpt-use` for a pipx install —
then refreshes each copy of the skill it finds: the Claude Code plugin (`claude plugin update`), git
clones under `~/.agents/skills`, `~/.claude/skills` or `~/.codex/skills` (`git pull --ff-only`), and
copied folders (it writes the skill shipped inside the package). Those three directories and the
Claude Code plugin registry are the supported discovery scope. The route is read from where the
package is installed (`importlib.metadata`), and versions are compared as PEP 440 versions, so a
pre-release never looks newer than the release it precedes.
Every other command checks for a
newer release at most once a day and prints one line to stderr when there is one;
`CHATGPT_USE_NO_UPDATE_CHECK=1`, the family-wide `USE_NO_UPDATE_CHECK=1` or `CI` turns that off.
Nothing installs until you run `upgrade`.

Maintainers release with `scripts/release.sh <version>` (`--dry-run` first): it bumps the version,
tags, waits for the PyPI publish, and prints the `uvx` / `uv tool` lines for the release notes.

---

## Usage cheatsheet

```bash
# Closed loop — dispatch a task; ChatGPT DOES it on the project via its MCP
# connector (read/build/test/logs) and reports back. Needs the connector
# connected + an `mcp --profile full` server running; uses a non-Pro model.
# Custom MCP apps need a PAID ChatGPT plan; on Free, use `run` / `review`.
# Each message @-mentions the app (--connector, default chatgpt-use) so its
# tools are offered; --model current skips the model picker.
chatgpt-use work "<task>"
#   --retries N    deprecated and ignored: accepted so existing commands still parse. default 1
#   --loop         multi-turn: ChatGPT ends each report STATUS: DONE|CONTINUE; we auto-
#                  send "continue" until DONE — lets ONE task span many tool steps
#   --max-turns N  cap on loop turns (default 8)
#   --timeout S    per-turn wall-clock; work waits ≥1200s so a build/test can finish

# Re-sync the connector after restarting the mcp server (re-runs tools/list).
chatgpt-use refresh [--connector chatgpt-use] [--url <settings-url>]

# Sidekick — plain question (harness is the brain)
chatgpt-use ask "<question>" [--file <path> ...] [--image <path> ...] [--profile auto|relay|"Profile N"]

# Structured delegation — ChatGPT plans/reviews, returns a verdict packet
chatgpt-use ask "<task>" --mode plan|review|debug|research --file <ctx> [--json] [--model pro]

# Hand the packet to a local executor (dry-run unless --execute)
chatgpt-use ask "<task>" --mode plan --json > plan.json
chatgpt-use handoff plan.json --to codex|claude-code [--cwd <dir>] [--execute]

# One-time setup — generate ~/.chatgpt-use/auth.json (mcp auto-loads it)
chatgpt-use init

# MCP channel — native tools for a regular GPT-5.5 (see MCP setup below)
chatgpt-use mcp --port 8788 [--token <secret>] --cwd <project>
#   tools (read-only): read_file/list_dir/grep + git_status/diff/log/show/blame + list_skills/read_skill
#   tools (full only):  write_file/edit_file/bash
#   --profile read-only (DEFAULT, safe to tunnel) | full (trusted/local only)
#   --permission-mode safe (DEFAULT) | trusted | dangerous   (gates bash + secret-env filter)
#   --bash-timeout S   per-command limit for the bash terminal (full profile; 0=unlimited)
#   --skills-dir <dir> root for list_skills/read_skill (default ~/.claude/skills; "" disables)
#   --auth-mode token (DEFAULT) | oauth                      (OAuth 2.1 + PKCE)
#   paths are workspace-sandboxed: absolute / ".." / symlink-escapes are rejected

# Full terminal for ChatGPT — let it run ANY command, like a shell (cwd + env persist):
chatgpt-use mcp --port 8788 --token "$(openssl rand -hex 16)" --cwd <project> \
  --profile full --permission-mode dangerous
#   ⚠️ 'dangerous' = NO command gating. Anyone with the URL + token gets a real
#      terminal on this machine. Keep the token secret; prefer NOT tunneling it.

# Mode 2 — brain (experimental browser tool loop)
chatgpt-use run "<task>" [--cwd <dir>] [--approve] [--max-steps N]
# Mode 3 — drop-in model (Claude Code keeps its loop; ChatGPT is the model)
chatgpt-use serve --port 8787   # then: ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude

# shared channel flags
#   --model     instant | medium | high | "extra high" | pro   (Pro is browser-only)
#   --profile   auto (default) | relay | "Profile 3"
#   --session   reuse a chrome-use tab group   --project  file under a ChatGPT Project
```

### MCP channel setup (regular GPT-5.5)

`chatgpt-use mcp` exposes the project tools (`read_file`/`write_file`/`list_dir`/`grep`/`bash`) as a
JSON-RPC MCP server so a **regular** GPT-5.5 can call them natively (Pro can't use MCP). Since ChatGPT
is in the cloud, expose the local server through a public HTTPS tunnel, then register it in
**ChatGPT → Settings → Apps → Add custom connector**:

```bash
chatgpt-use mcp --port 8788 --token "$(openssl rand -hex 16)" --cwd /path/to/project
cloudflared tunnel --url http://127.0.0.1:8788     # → paste the https URL into ChatGPT
#   connector URL:            https://<your-tunnel>/mcp
#   connector auth header:  Authorization: Bearer <your token>
```

⚠️ **Default is `--profile read-only`** (read_file/list_dir/grep, paths sandboxed to `--cwd`), so a
tunneled server can't write files or run shell. Only pass `--profile full` on a **trusted, non-exposed**
setup — there `bash`/`write_file` run without approval, so a leaked tunnel URL + token = shell access to
`--cwd`. Always use a random `--token`, scope `--cwd`, and prefer ephemeral tunnels.
**Full step-by-step + security notes: [`docs/mcp-setup.html`](docs/mcp-setup.html).**

### Give ChatGPT a real terminal

Under `--profile full`, the `bash` tool is a **persistent shell session**, not one-off commands:
the working directory and exported environment **carry over between calls**, so ChatGPT can
`cd build/ && cmake .. && make`, then `./run_tests` in the next call, then `export RUST_LOG=debug`
and have it stick — exactly like a terminal. Each command is bounded by `--bash-timeout` (default
300s; `0` = unlimited) so a hung command can't freeze the server, and a fresh session starts on each
server restart.

Command gating depends on `--permission-mode`:

| Mode | What `bash` may run |
|---|---|
| `safe` (default) | blocks destructive (`rm -rf`…), network (`curl`/`ssh`…), and `$(…)`/backticks; strips secret-looking env |
| `trusted` | blocks only catastrophic commands; still strips secret env |
| `dangerous` | **no gating at all — a full, unrestricted terminal**; full env passed through |

So to let ChatGPT "run any command like a terminal", run the server with
`--profile full --permission-mode dangerous`. That is a remote shell on your machine for anyone
holding the URL + token — use a strong random `--token`, scope `--cwd`, and **strongly prefer keeping
it local / off any public tunnel**. The server prints a loud warning when started this way.

> **Required one-time setup — turn off the per-call approval prompt.** ChatGPT pops an
> *"Allow ChatGPT to use chatgpt-use? Deny / Allow once / Always allow"* dialog before **every**
> connector tool call. An automated `work` run can't click it, so the call hangs and never reaches
> the server (you'll see `work` stall with no output, and nothing in the server log). Fix it once:
> in any chat, when the dialog appears click **Always allow → Always allow (without confirmation)**,
> or set it under **Settings → Apps → chatgpt-use → permissions**. After that the closed loop is
> truly hands-off. (This is *you* granting standing approval to an unrestricted terminal — deliberate
> by design; the tool will not auto-click that safety prompt for you.)
>
> **Diagnosing:** the server logs every request — `[mcp] → tools/call bash {…}` in
> `~/.chatgpt-use/mcp.log` means a call genuinely arrived. If a `work` run "reports success" but no
> such line appears, ChatGPT regurgitated cached/project-memory output without actually running the
> tool — check the log (and, for side-effecting commands, the real filesystem) to be sure.

### Let ChatGPT use your local agent skills

If this machine has agent **skills** (the `~/.claude/skills/<name>/SKILL.md` ecosystem — browser
automation, email, image generation, Feishu/Lark ops, …), ChatGPT can discover and run them through
two connector tools:

| Tool | What it does |
|---|---|
| `list_skills` | lists every skill on the machine (name + one-line description) |
| `read_skill {name}` | returns that skill's full `SKILL.md` + a listing of its files |

The flow is `list_skills → read_skill → bash`: ChatGPT discovers a skill, reads how to use it, then
runs its CLI with the persistent `bash` terminal. **Live-verified across all three skill shapes** (the
server log confirms the actual tool calls each time):

| Skill shape | Example | What ChatGPT did (from the server log) |
|---|---|---|
| Prompt-only | `chinese-commit` | given a natural task with no tool names, it **auto-triggered** `list_skills → read_skill chinese-commit`, then produced a Conventional-Commits message following the skill |
| CLI wrapper | `chrome-use` | `read_skill` then `bash chrome-use --help` |
| Bundled script | `lark-slides` (its `xml_text_overlap_lint.py`) | `read_skill` → ran the script, hit a usage error, **ran `--help` to learn the flag, self-corrected**, then ran it with `--input`; output matched the locally-computed ground truth exactly |

Two requirements:
- **Profile / approval:** discovery tools are read-only (available in any profile); actually *running*
  a skill needs `--profile full` (the `bash` tool) and the one-time "always allow" above.
- **The skill's CLI must be on the server's `PATH`.** Skills are mostly thin wrappers over a CLI
  (`chrome-use`, `mailbox`, `imagegen`, the `lark-*` tools). If the server can't find the binary you'll
  see `command not found` — add its dir (e.g. `~/.local/bin`, `~/.bun/bin`) to the server's `PATH`
  (in the service unit's `Environment`, or the shell that launches `mcp`).

`--skills-dir <dir>` points discovery at a different root; `--skills-dir ""` disables it. Note: skills
written purely for the Claude Code harness (those that say "use the Read/Edit tool") won't translate —
but anything CLI-backed runs fine through `bash`.

### Working long enough · loops · scheduled runs

ChatGPT can sit quiet for minutes while a connector `bash` build/test runs. `work` is tuned for that:
it waits up to `--timeout` (≥1200s) per turn and only gives up after ~3 min of *total* silence (no
streaming, no active-tool indicator). So a single `work` turn already covers a multi-minute build.

For tasks too big for one reply, **`--loop`** spans turns: ChatGPT ends each report with
`STATUS: DONE` or `STATUS: CONTINUE`, and `work` auto-sends "continue" until it's DONE (or `--max-turns`):

```bash
chatgpt-use work "port every callsite of send() to send_with(), run cargo test after each, until green" \
  --loop --max-turns 12 --retries 2
```

**Scheduled / recurring work** — drive `work` from `cron` (or a systemd timer). The job needs the
user's Chrome running and logged into ChatGPT (chrome-use relays through the live browser), and the
`mcp` server + tunnel up. A crontab line is enough:

```bash
# nightly "smoke" report at 03:00 — edit the task + path, then:
0 3 * * *  /home/you/.local/bin/chatgpt-use work "run the test suite and summarize failures" >> ~/.chatgpt-use/nightly.log 2>&1
# every result is appended to ~/.chatgpt-use/ledger.jsonl (kind:"work")
```

---

## Development

The Python package lives in `src/chatgpt_use`, with the CLI contract in
`docs/contract/contract.json` as the arbiter. The toolchain is pinned, so a checkout
plus one command is enough:

```bash
mise install        # the pinned tools (python, uv, hk, ruff, typos, taplo, …)
mise run setup      # + uv sync --locked
mise run check      # every quality gate — the same set CI runs
mise run fix        # apply the automatic fixes
```

`mise run check` is `hk check --all`: ruff format + lint, typos, taplo, hk-validate,
actionlint, zizmor, osv-scanner, ty, pytest and import-linter. `hk` also
installs the git hooks (`pre-commit` fast, `pre-push` full), so the same gates run
before a commit. CI runs that identical command on every pull request and on pushes to
`main`, plus pytest on Linux against Python 3.12 — the versions and platforms the
classifiers claim are exactly what CI runs. The program is Linux-only: **macOS is not supported**
(the shell tool is POSIX `sh`, and the process-group handling the tools rely on is Linux's).

The Rust reference has been removed: this package is the implementation, not a port
alongside one. Its behaviour is fixed by `docs/contract/contract.json`, by the
deviations recorded in `docs/contract/BASELINE.md`, and by the checked-in page
probes in `scripts/probe-js`. The package's layers and their import direction are
in `docs/architecture.md`, the test suite in `docs/testing.md`.

---

## Roadmap

- [x] Design: three modes on one `chrome-use`-driven channel
- [x] Channel core (send / poll / parse) — ported from `chatgpt-imagegen`, **live-verified**
- [x] Tool protocol + parser + executor (`read_file`, `write_file`, `bash`, `grep`, `list_dir`) — unit-tested
- [x] Mode 1 `ask` (one-shot, no tools) — **live-verified end-to-end**
- [x] Mode 2 `run` agent loop + approval gate — implemented (see fidelity note ⬇)
- [x] Mode 3 `serve` — Anthropic-compatible `/v1/messages` shim → Claude Code drop-in — implemented PoC
- [x] PyPI distribution: `uvx chatgpt-use` (ephemeral) + `uv tool install chatgpt-use` (persistent)
**Borrowed strengths → the main line (all live-verified unless noted):**
- [x] **Structured delegation** — `ask --mode plan|review|debug|research` gathers `--file` context, sends a
  typed machine-delegation packet, parses a strict `verdict: proceed|revise|blocked` packet (fail-fast).
  **Live-verified** (from `codex-chatgpt-bridge`).
- [x] **Read-only profile (default) + workspace sandbox** — `mcp --profile read-only|full`; paths reject
  absolute/`..`/symlink-escape. Safe to tunnel by default. (from `coding-tools-mcp`)
- [x] **More tools** — `git_status/diff/log/show/blame` (read-only) + `edit_file` (exact unique replace).
- [x] **Permission modes + secret-env filtering** — `--permission-mode safe|trusted|dangerous` gates
  destructive/network/substitution `bash`; secret-looking env vars stripped. (from `coding-tools-mcp`)
- [x] **OAuth 2.1 + PKCE** — `mcp --auth-mode oauth` (discovery/register/authorize/token); full flow
  verified locally. Token-in-URL stays the ChatGPT-verified default. (from `coding-tools-mcp`)
- [x] **`init`** — `chatgpt-use init` writes `~/.chatgpt-use/auth.json`; `mcp` auto-loads it. (from `devspace`)
- [x] **`--model` flag** — select the composer effort level (instant/medium/high/extra high/**pro**) or a model family (`Latest`, `GPT-5.5`, …). Rewritten 2026-09-10 for ChatGPT's slider-based picker; located structurally and verified on the slider index, because the button label drifts
  on the browser channel. **Live-verified** (DOM-reverse-engineered: CDP-click the picker, JS-click the item).
- [x] **Executor handoff** — pipe a delegation packet into a local agent. `--to` is **required** (never a
  silent codex default); dry-run by default. **Live-verified** (dry-run + a real run). Optional side-bridge.
- [x] **MCP channel** — local MCP JSON-RPC server exposing the tools to a *regular* GPT-5.5.
  **Live-verified end-to-end**: registered as a custom connector (Settings → Apps, Developer mode,
  No-Auth + token-in-URL) over a **named cloudflared tunnel**, then in an Instant chat ChatGPT called
  `read_file` and returned a random probe string only our server could produce. Named-tunnel recipe (the
  part that's fiddly): `--protocol http2` to dodge a local WARP+QUIC clash, and
  `--config /dev/null --credentials-file <this-tunnel.json>` so the default tunnel's secret isn't reused.
  Pro still can't use connectors — use Instant/Thinking.
- [x] **Append-only ledger** at `~/.chatgpt-use/ledger.jsonl` (ask/delegate/handoff events). [ ] `<xml-system-reminder>` tail anchors + `PROTOCOL.md` fallback still pending (for the Mode-2 loop).
- [x] **Release** — the Python package on PyPI; `uvx chatgpt-use@<version>` and `uv tool install chatgpt-use` are the documented paths.
- [x] **Closed-loop robustness** — `work` waits through multi-minute connector turns (chip-only
  active-tool detection that never matches the reply's own prose; a hard idle ceiling so a finished
  reply's DOM re-render can't wedge the wait; ≥1200s per-turn budget; heartbeat logs `msgs`/`len`),
  reports a thin/hedging reply as `incomplete` without sending the task again, and spans many tool
  steps via a `STATUS: DONE|CONTINUE` sentinel (`--loop`/`--max-turns`). Scheduling recipe (cron) in
  the README.
  **Live-verified**: a single `work` turn returned the 3 real latest commit subjects + `pyproject.toml`
  version `0.0.1`; `--loop` advanced turn 1 → "continue" → turn 2 against live ChatGPT-Instant.
- [x] **Persistent terminal** — under `--profile full`, `bash` is a real shell session: cwd + exported
  env carry over between calls, bounded by `--bash-timeout`. With `--permission-mode dangerous` it's an
  unrestricted terminal for ChatGPT. **Live-verified end-to-end** (server log + on-disk side effect): a
  hands-off `work` run made ChatGPT call `bash` to write a fresh random nonce to a file, confirmed by
  `[mcp] → tools/call bash …` in the log AND the file appearing on disk with the exact nonce.
- [x] **Local skill discovery** — `list_skills` + `read_skill` MCP tools expose the machine's
  `~/.claude/skills` ecosystem; ChatGPT discovers a skill, reads its `SKILL.md`, then runs its CLI via
  the `bash` terminal. **Live-verified across all three skill shapes** (server log): prompt-only
  (`chinese-commit`, auto-triggered from a natural task), CLI wrapper (`chrome-use`), and bundled script
  (`lark-slides` lint — ChatGPT even ran `--help` to self-correct the flags, output matched ground truth).
  `--skills-dir` configures/disables the root. (Skill CLIs must be on the server's PATH.)
- [x] **Request logging** — the MCP server logs every method to `mcp.log` (`→ tools/call <tool> <args>`),
  so you can verify a connector call actually reached the server vs. ChatGPT regurgitating cached output.
- [x] **Connector approval gotcha (documented)** — ChatGPT prompts *Allow once / Always allow* before each
  connector tool call; the automated loop can't click it, so calls hang until you set the connector to
  "always allow without confirmation" once. This was the real cause of the closed loop's earlier flakiness.
- [x] **`refresh`** — `chatgpt-use refresh` re-syncs the connector after an `mcp` restart. **Live-verified**
  (DOM-reverse-engineered: deep-link `#settings/Connectors` → click the `chatgpt-use` connector → click
  its `Refresh` button, all via JS `.click()`); prints the controls it saw if it can't find one.

**Kept as open research tracks (not abandoned):**
- [x] Mode 2 `run` (autonomous browser tool loop) — the "model often refuses" verdict turned out to be two transport bugs, not model behaviour: typed newlines were submitting the system prompt one line at a time, and the reply parser matched a markdown fence that rendered text never contains. With both fixed the loop runs end-to-end (turn 1 calls a tool unprompted; the one-shot **priming nudge** is now a rarely-used fallback). Still experimental — it's a text protocol over a chat surface.
- [ ] Mode 3 `serve` (Anthropic drop-in) — same wall; PoC only for now.
- [ ] Optional UI shell (TUI / menubar) for live progress & approval.

> **Status (honest):** Two channels are now live-verified end-to-end against real ChatGPT.
> **Browser channel:** `ask`, structured delegation (`ask --mode plan` → a valid `DelegationPacket`),
> `--model pro` (switches the level on the page), and `handoff` all work, filing under the project.
> **MCP channel:** a regular GPT-5.5 (Instant) called our local `read_file` over a named cloudflared
> tunnel and returned a random probe string — so **ChatGPT genuinely runs our tools**, no role-play.
> The only thing still unsolved is **Modes 2 & 3** (making *web* ChatGPT autonomously call tools via a
> text protocol) — that hits the role-play wall; the MCP channel is the right way to get native tools.

---

## Credits

Stands on the shoulders of [`chrome-use`](https://github.com/leeguooooo/chrome-use) (browser
automation), [`chatgpt-imagegen`](https://github.com/leeguooooo/chatgpt-imagegen) (the web-driving
playbook), and [`cookie-use`](https://github.com/leeguooooo/cookie-use) (the CLI-on-chrome-use model).

Idea seeded by [@VincentLogic](https://x.com/VincentLogic/status/2066800292604026943).

## License

MIT

<!-- use-family -->
## The `*-use` family

Small, composable CLIs that give an AI agent hands on one real thing. Same shape
everywhere: `curl … install.sh | sh` to install, `npx skills add leeguooooo/<name>`
to teach your agent, JSON on stdout.

| Repo | Gives your agent |
|---|---|
| [chrome-use](https://github.com/leeguooooo/chrome-use) | A real browser — logged-in sessions, forms, scraping, screenshots |
| [mail-use](https://github.com/leeguooooo/mail-use) | Email — read, search, send, triage across Gmail / QQ / 163 / any IMAP |
| [iphone-use](https://github.com/leeguooooo/iphone-use) | A real iPhone — tap, type, screenshot, pull on-device data |
| [wechat-use](https://github.com/leeguooooo/wechat-use) | WeChat on macOS — send messages, query contacts and history |
| [discord-use](https://github.com/leeguooooo/discord-use) | Discord — messages, channels, forums, webhooks (REST-only, Rust) |
| [cookie-use](https://github.com/leeguooooo/cookie-use) | Many logged-in accounts per site — capture, switch, apply sessions |
| [profile-use](https://github.com/leeguooooo/profile-use) | Your personal profile, safely — fill signup / KYC / checkout forms |
| [bitwarden-use](https://github.com/leeguooooo/bitwarden-use) | Bitwarden / Vaultwarden — headless passkey (FIDO2) login |
| [computer-use](https://github.com/leeguooooo/computer-use) | The macOS desktop itself |
| [pixcake-use](https://github.com/leeguooooo/pixcake-use) | Read-only PixCake probing — snapshot / diff / SQLite inspection |

## Author

Built by **郭立 (Guo Li / leeguoo)** — [leeguoo.com](https://leeguoo.com/about) · [GitHub](https://github.com/leeguooooo) · [X](https://x.com/leeguooooo) · more tools in the [*-use family](https://github.com/leeguooooo/plugins).
