# Migration register: every feature, its parity class, its issue

The migration plan says *when* things are built. This file says, for **every**
public feature, whether the Python port owes it and how hard that debt is.

The rule it enforces: a feature does not disappear from the port because it is
less important than `ask`. Each one is classified, and an experimental feature
is still a feature.

## Classes

| Class | The port owes | Release blocking |
|---|---|---|
| **required** | Full behavior parity, proven by the parity gate in the row. | yes |
| **experimental** | Parity of the observable contract, but its *reliability* is not a gate. A run that cannot be made to work is reported as such, not silently dropped. | no — but it must ship or be explicitly removed |
| **intentionally_removed** | Nothing. The row names the issue or note that removed it. | n/a |
| **deferred** | Nothing in this migration. The row names the follow-up issue that owns it. | no |

`required` does not mean "important". It means **a machine caller depends on the
exact bytes**, and a port that changes them breaks that caller.

## The register

| Feature | Surface | Class | Gate | Issue | Note |
|---|---|---|---|---|---|
| `ask` (Mode 1) | CLI, envelope | required | P3, P4 | #16 | The reference path. Envelope, status strings and exit codes are exact. |
| `ask --output-schema` | CLI, envelope | required | P3, P4 | #16 | `schema_violation` / `unparseable` / `schema_error` are three different codes; collapsing them is a break. |
| `ask --mode plan\|review\|debug\|research` | CLI, packet | required | P7 | #17 | Prints a **packet**, not an envelope, even with `--json`. |
| `ask --stdin` / `--no-stdin` | CLI | required | P1 | #14 | The auto-read deadlines (first byte, total) and the 512 KiB cap are behavior, not implementation. |
| `ask --image` | CLI, browser | required | P1 | #14 | png/jpg/jpeg/gif/webp only; plain ask mode only. No new upload path is added. |
| Receipts (`--request-id`, `status`) | CLI, files | required | P5, P12 | #16 | The "may this id be sent again" rule and the receipt field set are both frozen. |
| `resume` | CLI, envelope | required | P3, P5 | #16 | Observes; never resubmits. A request with no conversation is `submission_unknown`. A request that is already over is reported, not re-read: `already_finished`, and no browser is opened (PR #48 review — a deliberate divergence from the Rust reference, which attaches again). |
| `cancel` | CLI, envelope | required | P3, P4, P5 | #16 | Exit 0 for `cancelled` *and* `already_finished`. Kills only its own process. |
| The surface lock and global concurrency 1 | process | required | P13 | #4, #6 | The lock file is shared with the Rust binary during the transition. |
| Subprocess deadlines | process | required | P13 | #2 | The `timeout` error kind is part of the contract, not a detail. |
| `run` (Mode 2) | CLI | **experimental** | P1 | #17 | The product calls it experimental: a text tool protocol over a chat surface. Ship it or remove it on purpose; do not drop it silently. |
| `serve` (Mode 3) | HTTP/SSE | **experimental** | P10 | #19 | The README calls this "the most ambitious and most fragile mode". The *shape* (routes, SSE order, `tool_use`) is required; the reliability is not a gate. |
| OAuth mode of the MCP server | HTTP | required | P11 | #18 | Token mode is the default; OAuth is opt-in and its negative paths (`reused code`, `expired`, `invalid PKCE`) are contract. **P11 passes:** the mode is served by `mcp --auth-mode oauth`. |
| MCP `mcp` (HTTP) | HTTP/JSON-RPC | required | P9 | #18 | ChatGPT calls it; the JSON-RPC codes are exact. |
| MCP `agent-mcp` (stdio) | stdio/JSON-RPC | required | P9 | #18 | An agent calls it; `busy` is returned at once rather than queued. |
| Local tools + permission modes | tool layer | required | P8 | #17 | The catalog, the schemas, the destructive/network/substitution rules and the secret-env filter are all contract. |
| `work` (closed loop) | CLI | **experimental** | P1 | #17 | Depends on the connector staying fresh and on Instant tool-calling, both described in the README as flaky. |
| `refresh` | CLI, browser | **experimental** | P1 | #17 | Automates one settings-UI click; it has broken before and can break again. |
| `handoff` | CLI | required | P7 | #17 | The packet wire format is consumed by Codex/Claude Code. |
| `review` | CLI, worktree | required | P1 | #17 | The throwaway worktree and the read-only tool set are observable. |
| `init` | CLI, file | required | P12 | #14 | Writes the token `mcp` loads. |
| `upgrade`, `--check`, `--json` | CLI, release | required | P14 | #7 | The install route it detects and the JSON shape are both observable. |
| The daily update notice | stderr | required | P12 | #7 | One line, at most once a day, stderr only, suppressed by three variables. |
| Pacing warnings and the cooldown | stderr | required | P12 | #16 | `CHATGPT_USE_IGNORE_COOLDOWN` and the two thresholds are documented environment. |
| The update-check cache | file | required | P12 | #7 | `${XDG_CACHE_HOME:-~/.cache}/chatgpt-use/update-check.json` is a state path. |
| **A *new* generic attachment, upload or download path** | — | **intentionally_removed** | — | #13 (exclusions) | The existing `ask --image` upload is required parity (above) and is preserved. What is excluded is *growing* the product: no generic file attachments, no artifact download, no new transport. Corpus 6.1–6.3 describe those absent paths. |
| **Porting `channel.rs` / `tools.rs` module for module** | — | **intentionally_removed** | — | #11 | The epic forbids it. The split is by responsibility. |
| **A DI container / event bus / plugin framework** | — | **intentionally_removed** | — | #11 | No generic framework without two concrete uses. |
| **Custom MCP / HTTP / JSON-RPC / CLI / lock implementations** | — | **intentionally_removed** | — | #18, #19, #4 | Maintained libraries cover them; a ~40-line lock module stays because interoperability with the Rust lock is the constraint. |
| **The `filelock` / `portalocker` lock** | — | **intentionally_removed** | — | #4 | Rejected in ADR 0001: not byte-compatible with the Rust `flock` during the transition. |
| **PyInstaller standalone binaries as the primary route** | — | **deferred** | — | #7 | Revisit only if a platform proves to need it. |

The Windows lock tests are **not** deferred: P13 requires the process and lock
tests to pass on every declared platform, including Windows and Rust-lock
interoperability. They are owed by #5, and this register does not soften that —
it is why there is no "deferred Windows tests" row above.

## What "experimental" does *not* mean

It does not mean "may be skipped". `run`, `serve`, `work` and `refresh` are
named in the delivery of #17 and #19. The class only says their **reliability**
is not release-blocking: the port ships them, keeps their observable contract,
and says honestly when one does not work on a given account.

If any of them is dropped, it is moved to `intentionally_removed` here, with the
issue that decided it. A silent omission is the failure this table exists to
prevent.

## Related

- [`migration-plan.md`](migration-plan.md) — phases, dependencies, P1–P14.
- [`adr/0001-python-migration.md`](adr/0001-python-migration.md) — the architecture.
- [`architecture.md`](architecture.md) — the layers, the import direction, the resource ownership.
- [`testing.md`](testing.md) — the test suite and what it does not prove yet.
- [`contract/BASELINE.md`](contract/BASELINE.md) — dispositions and the pinned tree.
