# ADR 0005 — the process layer stays hand-written (`sh` is not adopted)

- **Status:** accepted
- **Date:** 2026-12-07
- **Issue:** #67
- **Supersedes:** nothing.

## Context

Issue #67 asks to reduce the custom process-launching code by adopting
[`sh`](https://github.com/amoffat/sh) where it provides the behaviour this
project needs, to keep the smallest necessary supervisor for the guarantees
the library does not provide, and to record which paths use `sh` and why.

`sh` 2.4.0 is the current release (PyPI, checked 2026-12-07). It documents
Python 3.10–3.14 and Unix-like systems; the project is Linux-only.

The process layer the issue is about already exists and is shared:

- `adapters/process/output.py` — the byte-bounded capture, the ONE wait
  lifecycle (deadline, cancel, cap, process-group kill, the bounded drain),
  and the `End` outcomes;
- `adapters/process/runner.py` — the `ProcessRunner` port, a thin
  configuration of the above;
- `adapters/git/command.py`, `adapters/tools/search.py`,
  `adapters/tools/shell.py` — the call sites that reuse it.

So the question is narrow: **does any call site get simpler because of
`sh`?** This ADR answers it with an inventory of every process launch, a
prototype of `sh` against the invariants the project already keeps, and the
decision.

## Decision

**`sh` is not adopted. The dependency is not added, and no call site changes.**

This is not a verdict on the library. `sh` is a good, maintained wrapper for
one-shot commands — it resolves the binary, quotes the arguments, takes an
environment, a working directory, a timeout and a set of passed descriptors,
and returns the output as text. The mismatch is one of shape: `sh` is a
convenience layer for a command that is expected to behave, and **every**
call site in this codebase is a *supervised* command whose whole point is
what happens when the command misbehaves — it floods the pipe, it outlives
its deadline, it leaves a descendant behind, it is cancelled mid-flight, or
it does not exist.

### The inventory

Every process launch in `src/` and `scripts/`, classified as the issue asks
(simple one-shot / bounded / persistent shell / owned long-running child):

| # | Site | Command | Class | Mechanism today |
|---|---|---|---|---|
| 1 | `adapters/browser/process.py:520` | `chrome-use` | owned long-running child | `asyncio.create_subprocess_exec`, a shielded spawn, a deadline, one cleanup path |
| 2 | `adapters/tools/shell.py:113` | `sh -c <command>` | bounded | `subprocess.Popen` + `wait_bounded` |
| 3 | `adapters/tools/shell.py:145` | `sh -c <wrapper>` (persistent state) | bounded | `subprocess.Popen` + `wait_bounded` |
| 4 | `adapters/git/command.py:171` | `git rev-parse` (x3, discovery) | bounded | `run_bounded`, 64 KB cap, scrubbed environment |
| 5 | `adapters/git/command.py:267` | every other `git` command | bounded | `run_bounded`, 1 MB cap, scrubbed environment, the caller's cancel flag |
| 6 | `adapters/git/command.py:481` | `git config --get-regexp` (filter drivers) | bounded | `run_bounded`, fails closed on an incomplete read |
| 7 | `adapters/tools/search.py:144` | `ripgrep` | bounded | `run_bounded`, `pass_fds` for the verified directory |
| 8 | `adapters/process/runner.py:58` | `codex exec`, `claude -p` (handoff) | bounded | `run_bounded`, merged stderr |
| 9 | `infrastructure/upgrade.py:168` | `git -C <dir> rev-parse --show-toplevel` | simple one-shot | `subprocess.run`, 10 s timeout, scrubbed environment |
| 10 | `infrastructure/upgrade.py:266` | `pip`/`pipx`/`uv`/`git pull` (upgrade) | simple one-shot | `subprocess.run` behind an injected `runner` port |
| 11 | `scripts/prepare-release.py:56` | `git tag --list`, `git log` | simple one-shot | `subprocess.check_output`, scrubbed environment, **stdlib only** |

Ten of the eleven are supervised commands. The three one-shot sites (9, 10,
11) are the only candidates for a convenience wrapper, and each of them is
barred for a reason of its own — see *The three one-shot sites* below.

### The prototype

`sh` 2.4.0 was installed in a scratch environment and exercised against the
invariants the project keeps. The measurements (2026-12-07, this machine):

| Invariant | What `sh` does | What the project does |
|---|---|---|
| **Bounded capture, applied while the pipe is read** | No byte cap. `yes hello \| head -c 20000000` was captured in full — 18,874,364 bytes — and no truncation attribute exists (`internal_bufsize` counts CHUNKS, not bytes). | The cap is applied at the pipe: both streams are drained into capped buffers, and the child is stopped when the cap is reached. |
| **The output is a PREFIX, and the caller is told** | No flag. A descendant that inherited stdout made `sh` stop reading after a 2 s grace (`threading.Timer(2.0, ...)` in `_process_exit_cleanup`) and hand back an **empty** stdout — a silently incomplete answer. | `End.capped` and `End.pipe_held` are different facts, and both are reported (`truncated` / `partial`). |
| **A timeout stops the whole tree** | No. The timeout signals the direct child only (`OProc.signal` -> `os.kill(self.pid, sig)`); `kill_group` is a separate method the timeout path never calls. A `sleep 30` descendant was **still alive** after `sh`'s timeout. | `kill_tree` signals the child's process group (`os.killpg`), because the child is a session leader (`start_new_session=True`). |
| **Cancellation** | No. A timeout is not a cancellation: there is no flag to set, so a cancelled review cannot stop the `git` it started. | A `threading.Event` is polled by the one wait loop, and the child is killed when it is set. |
| **A non-zero exit** | Raises `ErrorReturnCode_3` — every call site has to catch it to learn the exit code it already wanted. | The exit code is a field of the result, next to the `End` that says how the run ended. |
| **A missing executable** | Raises `CommandNotFound` (an `AttributeError`) when the attribute is resolved. | `FileNotFoundError("git is not installed")` — the same fact, with the name in it. |
| **The captured text** | `bytes`; the caller decodes it. | `str`, decoded once with `errors="replace"`. |
| **The environment** | `_env` REPLACES the child's environment entirely (measured: a child given `_env={"FOO": "bar"}` saw only `FOO`). | `subprocess.Popen(env=...)` takes the environment of the child only — the same guarantee, and `os.environ` is never swapped. |
| **Working directory, passed descriptors, a new session** | Supported (`_cwd`, `pass_fds`, `new_session`, `new_group`). | Supported (`cwd`, `pass_fds`, `start_new_session=True`). |

What `sh` has that the project does not use: the `sh.<command>` sugar, the
baked-argument compiler, the long-option `--name=value` handling, and the
background/streaming helpers. None of them is the reason to add it: the first
two are ergonomics for call sites that do not exist here (every argv in this
codebase is built by hand and passed as a list), and the last would replace
the byte-bounded drain this project already owns.

### The three one-shot sites

The three sites that are not supervised commands are the only ones `sh` could
have taken, and each is barred by something that is not a preference:

1. **`scripts/prepare-release.py` runs on the stdlib alone.** The
   `prepare-release` CI job runs `python3 scripts/prepare-release.py` with no
   `uv sync` and no virtualenv, so the script may only import the standard
   library. `import sh` there would break the release.
2. **`infrastructure/upgrade.py`'s `runner` is an injected port.** The tests
   pass a fake that records the calls; `sh` is not a `subprocess.run`, so
   replacing the port changes the port's shape and every test that uses it —
   to save nothing. `subprocess.run` already gives the timeout, the captured
   output, the exit code and the `GIT_*`-scrubbed environment in eight lines;
   `sh` would add `ErrorReturnCode` and `CommandNotFound` handling and a
   bytes-to-text decode on top.
3. **`git rev-parse --show-toplevel` (site 9)** is the same eight lines as
   site 10, for the same reason.

### The `GIT_*` redirectors

Issue #67 asks that git commands operating on an explicit directory are not
redirected by inherited `GIT_*` variables, and points at #42 for the audit of
the other call sites. The three git call sites outside the facade — the two
in `infrastructure/upgrade.py` and the one in `scripts/prepare-release.py` —
already build their environment without any `GIT_*` variable, so none of them
is redirectable today. The facade itself keeps a deliberate allowlist
(`GIT_EXEC_PATH`, `GIT_CONFIG_NOSYSTEM`, `GIT_CONFIG_GLOBAL`,
`GIT_CONFIG_SYSTEM`, `GIT_TERMINAL_PROMPT`) because those name things the
caller legitimately owns; a `sh` call would have to reproduce that allowlist
by hand to keep it. #42 stays open for the rest of its audit; nothing here
depends on it.

## Consequences

- **No new dependency.** `sh` is not in `pyproject.toml`, and the lockfile
  does not move.
- **The supervisor stays.** `adapters/process/output.py` remains the one
  place a child is started, waited for, capped and killed — and it stays one
  implementation for `run_bounded` (which starts the child) and
  `wait_bounded` (which waits for one the shell started).
- **The guarantees are unchanged, and they are already tested against real
  processes**: stdout/stderr pressure and a runaway child
  (`tests/python/test_process_lifecycle.py`), the cap and its byte unit, a
  grandchild holding the pipe, a descendant that leaves the process group, the
  deadline, the cancel flag, a missing executable and a descriptor above the
  `select` limit (`tests/python/test_process_output.py`).
- **The Python range is unchanged by this decision.** `sh` documents
  3.10–3.14, which is not the project's range: the project claims and tests
  Python 3.12 only, on Linux only (issue #68, `pyproject.toml`).
- A later reader who wants to argue with this has the measurements above.

## Rejected

- **Adopting `sh` for the one-shot sites** — the one site that could import
  it (`scripts/prepare-release.py`) must stay on the stdlib, and the other
  two are behind an injected port whose tests would have to change to buy
  nothing.
- **Keeping the supervisor but calling `sh` inside it** — the supervisor's
  value is the byte-bounded drain, the process-group kill and the cancel flag;
  `sh` provides none of the three, and wrapping it would add a second
  process model, which the issue forbids unless `sh` passes an invariant it
  does not.
- **Post-hoc truncation instead of a cap at the pipe** — the memory a
  runaway child costs is the point of the cap, and the issue forbids
  replacing the byte limit with a cut after the fact.
- **A second generic process framework** — the issue's own non-goal, and the
  ADR 0004 precedent: a dependency is added when it makes a call site
  simpler, and here it makes none of them simpler.
