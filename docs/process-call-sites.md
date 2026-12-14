# The synchronous subprocess call sites, and what the shared library changes

This is the audit issue #102 asks for: every place in `chatgpt-use` that
STARTS a child process and WAITS for it, what each of them promises, and
whether the shared process library (`process-kit`, the package of
`gazon1/pgroups`, pinned at v0.3.0) can keep those promises.

The decisions are here so that a migration is a mechanical job with a known
answer, and so that a call site nobody migrated has a written reason instead
of an omission.

ADR 0005 already inventoried every launch site in the repository (its table
lists eleven, and this audit confirms the list); what was missing is the
DECISION per site, and that is what this document is.

## What is in scope, and what is not

In scope: the SYNCHRONOUS launch/wait sites - the ones that start a child and
block until it ends. The browser adapter's `chrome-use` lifecycle is ASYNC
(`asyncio.create_subprocess_exec`), it has its own deadline and its own
cleanup, and issue #102 keeps it out of this audit. The upgrade path's two
`subprocess.run` calls are in scope as INVENTORY, and they keep what they
have (see below).

Out of scope by the issue's own words: no cgroup Supervisor, no browser async
lifecycle, no shell policy, no agent host-security policy.

## The library, in the words this audit uses

`process-kit` v0.3.0 exposes four things:

- `CommandSpec(executable, args, cwd, env, pass_fds)` - WHAT to run. The
  environment has three states and not two: `None` inherits, `{}` is
  deliberately empty, and a mapping is explicit.
- `ProcessPolicy(strategy, timeout, streams, stdout_cap, stderr_cap)` - HOW to
  supervise it. The strategy is a closed set of two: `OwnedProcessGroup` (a
  fresh session the invocation owns; the group is killed) and
  `DirectChildOnly` (the caller's own group; only the child is signalled).
  `streams` is `INHERITED`, `CAPTURED` or `MERGED`.
- `run(spec, policy, cancelled=..., stdin=..., inherit_stdin=...)` - the one
  entry point. It returns a `RawResult` with a TYPED outcome: `Exited`,
  `TimedOut`, `Cancelled`, `Capped`, `CaptureFailed`, `IncompleteCapture` or
  `SpawnFailed`. A child that refused the signal is handed back as
  `LeftRunning`, and the caller owns it from that moment.
- `stop_left_running(handle)` - how a caller ends that child.

Four differences from the local mechanics matter for every call site below,
so they are stated once here:

1. **The local `End` has five values; the library has seven outcomes.**
   `Exited`/`TimedOut`/`Cancelled`/`Capped`/`IncompleteCapture` map one to
   one onto `exited`/`timed_out`/`cancelled`/`capped`/`pipe_held`. The two
   that do not map are `CaptureFailed` (a pipe that could not be READ - the
   local drain reports a read error as `capped`, because the text is a prefix
   either way) and `SpawnFailed` (the local code raised `FileNotFoundError`
   for a missing binary and let every other `OSError` out).
2. **A spawn failure is an outcome, not an exception.** The library says
   WHICH failure it was (`MISSING_EXECUTABLE`, `PERMISSION_DENIED`,
   `OTHER`); the local code said only "it did not start".
3. **A child that refused the signal is given back.** The local
   `kill_tree` fell back to killing the direct child and reaping it. A
   caller that has nowhere to put a handle has to stop it itself.
4. **A deadline is a positive number of seconds, or nothing.** A zero means
   "unlimited" in this application, and the library refuses a zero, so the
   translation belongs to the consumer (the shell adapter already does it).

## The inventory

Every row is a place where a child process is started. The facts are the ones
a caller could observe.

### 1. The Shell adapter - ALREADY ON THE LIBRARY (issue #85)

- **Site:** `src/chatgpt_use/adapters/tools/shell.py` - `run_oneshot` and
  `persistent_shell`, both through `process_kit.run`.
- **Argv:** `sh -c <command>`; the persistent path runs the static wrapper of
  issue #103 (`sh -c <wrapper> sh <command>`).
- **cwd:** the workspace.
- **Environment:** `filtered_env(mode)` - inherited (`None`) in the dangerous
  mode, a rebuilt and filtered mapping in the others; the persistent path
  adds the one internal transport variable of #103.
- **stdin:** INHERITED (`inherit_stdin=True`).
- **Streams:** `CAPTURED`, 1 MB per stream.
- **Timeout:** the caller's, with a zero budget translated to "no deadline".
- **Cancellation:** the caller's `threading.Event`.
- **Ownership:** `OwnedProcessGroup(drain_grace=2.0)` - the group is killed.
- **Result mapping:** the typed outcome becomes `ShellResult`'s own flags
  (`spawn_failed`, `timed_out`, `cancelled`, `truncated`, `pipe_held`,
  `capture_failed`), and a child that refused the signal is registered with
  the executor, which stops it.
- **Callers:** `ToolExecutor._bash`; the MCP server's persistent terminal
  (`composition.py` -> `ToolExecutor.persistent`).
- **Tests:** `tests/python/test_shell_pgroups_integration.py`,
  `tests/python/test_tools.py`,
  `tests/python/test_tool_executor_lifecycle.py`,
  `tests/python/test_persistent_shell.py`.
- **Decision:** DONE. Outside this audit; it is the reference for what a
  migration looks like.

### 2. `SubprocessRunner` - the handoff to `codex exec` / `claude -p`

- **Site:** `src/chatgpt_use/adapters/process/runner.py:58` ->
  `run_bounded` in `adapters/process/output.py`.
- **Argv:** the caller's list; the caller builds it in
  `application/workflows.py` (`_executor_argv`).
- **cwd:** the workspace.
- **Environment:** NOT PASSED - the child inherits the server's environment.
- **stdin:** none -> `DEVNULL`.
- **Streams:** MERGED - stderr goes into stdout, because the executor's report
  is one interleaved log.
- **Caps:** 1 MB on the merged stream (`DEFAULT_CAP`).
- **Timeout:** `default_timeout` (7200 s in `composition.py`) or the call's.
- **Cancellation:** the executor's flag, or the call's.
- **Ownership:** `start_new_session=True`, and the tree is killed with
  `killpg`, with a fallback to the direct child.
- **Result mapping:** `ProcessOutcome(returncode, stdout, stderr, end)`, with
  `end` one of `exited`, `timed_out`, `cancelled`, `capped`, `pipe_held`; a
  missing executable becomes `missing=True` and `returncode=-1`; any other
  spawn error is raised.
- **Callers:** `application/workflows.py` (the handoff), wired in
  `composition.py:219`.
- **Tests:** `tests/python/test_handoff_loop.py` (the runner's own
  guarantees: the deadline, the missing executor, the cap),
  `tests/python/test_workflows.py` (the handoff's own messages).
- **Library fit:** everything fits - `CommandSpec` with an inherited
  environment, `StreamMode.MERGED`, one byte cap, `OwnedProcessGroup`, the
  cancel flag, `DEVNULL` stdin.
- **Differences to map:**
  - `CaptureFailed` -> `capped` (what the local drain reported for a read
    error) OR a new value in the port's vocabulary. The port's five values
    are a contract (`application/ports.py`), so adding one is a contract
    change and not this audit's to make.
  - `SpawnFailed(MISSING_EXECUTABLE)` -> `missing=True`; the other two kinds
    -> raise `OSError(errno, message)`, because today they escape as
    exceptions.
  - `LeftRunning` -> `stop_left_running`, because the runner has no owner to
    hand a handle to and today the local code kills the direct child itself.
  - a zero timeout -> `None` (the runner's own legacy, at its own boundary).
- **Decision: GO.** The call site keeps its promises, the mapping is four
  rules, and the parity tests already exist as the shape of the change.

### 3. The Git facade - three launch sites

- **Sites:** `src/chatgpt_use/adapters/git/command.py` - `_probe` (the three
  `rev-parse` calls of `discover`), `_execute` (every other command) and
  `_configured_filters` (`git config --get-regexp`).
- **Argv:** explicit lists. `_execute` prefixes the per-command config (no
  hooks, no filter drivers, no external diff) and the diff flags.
- **cwd:** the repository root, or the caller's directory for `worktree
  remove`/`apply`.
- **Environment:** EXPLICIT - `scrubbed_environment()` (the caller's
  environment without `GIT_DIR` and its relatives), rebuilt per command.
- **stdin:** a payload for `git apply -` (`worktree.py:367`), otherwise none.
- **Streams:** `CAPTURED`.
- **Caps:** 64 KB for the discovery and the filter listing, 1 MB for the
  commands.
- **Timeout:** 60 s (`GIT_TIMEOUT`), or the facade's own.
- **Cancellation:** the CALL's flag, else the facade's.
- **Ownership:** `start_new_session=True`; the tree is killed with `killpg`.
- **Result mapping:** `ProcessResult(returncode, stdout, stderr, end,
  captured_bytes)`; the facade branches on `end in (cancelled, timed_out)`,
  on `stopped`, `partial` and `truncated`, and prints `end.value` in its
  messages.
- **Callers:** `ToolExecutor._git` (the `git_*` tools) and
  `adapters/tools/worktree.py` (the review worktree).
- **Tests:** `tests/python/test_git_facade.py` (the isolation, the caps, the
  environment, the redirectors), `tests/python/test_worktree_gates.py`,
  `tests/python/test_tools.py`.
- **Library fit:** everything fits. The `stdin` payload has to be encoded
  (`bytes`), the `pass_fds` are not used here, and the environment is
  explicit in both.
- **Differences to map:** the four of the preamble, of which two bite here -
  `CaptureFailed` (the facade's `partial`/`stopped` branches would see
  `capped`, exactly as today) and `SpawnFailed` (today a missing `git`
  raises `FileNotFoundError` out of `discover`; the mapping must keep
  raising it, because `GitError` is what the callers catch).
- **Decision: GO**, with the same mapping as the runner and the same parity
  requirement.

### 4. The search adapter - ripgrep

- **Site:** `src/chatgpt_use/adapters/tools/search.py:144` -> `run_bounded`.
- **Argv:** `[rg, ...parity flags, --json, -n, --, pattern, anchor]`, where
  the anchor is `/proc/self/fd/N` - the VERIFIED directory, handed over as a
  descriptor.
- **cwd:** not passed - the child runs in the server's directory and reaches
  the tree through the descriptor.
- **Environment:** not passed - inherited.
- **stdin:** none -> `DEVNULL`.
- **Streams:** `CAPTURED`.
- **Caps:** 8 MB (`RG_OUTPUT_CAP`).
- **Timeout:** 30 s (`GREP_TIMEOUT`).
- **Cancellation:** the caller's flag.
- **Ownership:** `start_new_session=True`; the tree is killed with `killpg`.
- **Passed descriptors:** the verified root (`pass_fds=[root_fd]`).
- **Result mapping:** `stopped`, `partial`, `truncated`, `stdout`, `stderr`,
  `returncode`, and `end.value` in the "stopped early" message.
- **Callers:** `ToolExecutor._grep` (the `grep` tool).
- **Tests:** `tests/python/test_grep_backends.py` (the missing binary, the
  caps, the shape), `tests/python/test_tools.py`.
- **Library fit:** everything fits, `pass_fds` included.
- **Differences to map:** `SpawnFailed` (today an `OSError` becomes
  `ValueError("grep: could not run ripgrep")` - the mapping must raise the
  same message) and `CaptureFailed` (-> `capped`).
- **Decision: GO**.

### 5. The upgrade path - INVENTORY, UNCHANGED

- **Sites:** `src/chatgpt_use/infrastructure/upgrade.py` -
  `_git_toplevel` (`git -C ... rev-parse --show-toplevel`) and
  `SystemUpgrade._run` (the injected runner, used for `pip install`).
- **Argv:** fixed tuples; no user input reaches them.
- **cwd:** `git -C` names the directory; `pip` runs in the caller's.
- **Environment:** the caller's environment without `GIT_*`; `pip` gets the
  caller's too.
- **stdin / streams / caps:** `capture_output=True`, `text=True`, and NO cap.
- **Timeout:** 10 s for the git query; the install has none.
- **Cancellation:** none.
- **Ownership:** none - `subprocess.run` leaves the child in the caller's own
  process group, and a timeout kills the direct child only.
- **Result mapping:** the return code and the text; a failure is a message.
- **Callers:** `application/upgrade.py` (the `upgrade` command).
- **Tests:** `tests/python/test_upgrade.py` (the runner is INJECTED, so the
  tests replace it and never start a process).
- **Decision: NO-GO, and it stays as it is.** Three reasons, and the first
  one is the deciding one:
  1. The infrastructure layer does not own process supervision. The import
     contract says the infrastructure layer depends on the domain and on
     nothing else of this project (`pyproject.toml`, the contract "the
     infrastructure layer owns the durable state"). A process library in
     that layer is a new responsibility, and the issue is explicit that no
     new abstraction layer enters this work.
  2. The runner is INJECTED (`runner=subprocess.run`), and the tests replace
     it. The library's `run()` is not injectable in the same shape, so the
     migration would change the seam the tests use.
  3. The semantics are not the library's: no cap, no group kill, no cancel
     flag. Adopting the library would CHANGE what these two calls do (a cap
     and a group kill appear), and this audit only accepts a migration that
     changes nothing.

### 6. The release script - INVENTORY, UNCHANGED

- **Site:** `scripts/prepare-release.py:56` - `git tag --list` and `git log`.
- **Argv:** fixed tuples; no user input reaches them.
- **cwd / environment:** the caller's, without the `GIT_*` redirectors.
- **stdin / streams / caps:** `check_output`, no stdin, no cap.
- **Timeout / cancellation:** none.
- **Ownership:** none - a plain child in the caller's own group.
- **Result mapping:** the text; a failure stops the release.
- **Caller:** the release script itself, run by a human.
- **Tests:** `tests/python/test_release_script.py`.
- **Decision: NO-GO, and it stays as it is.** The script is deliberately
  stdlib-only - it has to run before the package is installed, and it must
  not depend on the thing it is releasing. A process library is a dependency,
  and the calls are two read-only questions whose output git bounds itself.

## The decisions, in one table

| Call site | Strategy | Decision |
| --- | --- | --- |
| the shell adapter | `OwnedProcessGroup` | DONE (#85) |
| `SubprocessRunner` | `OwnedProcessGroup` | GO |
| the git facade (3 sites) | `OwnedProcessGroup` | GO |
| the search adapter | `OwnedProcessGroup` | GO |
| the upgrade path (2 sites) | none today | NO-GO, unchanged |
| the release script (1 site) | none today | NO-GO, unchanged |
| the browser adapter | - | out of scope (async) |

`OwnedProcessGroup` is the right strategy for all three GO sites, and the
reason is the ownership contract rather than the adoption: each of them
starts a child that may start children of its own (a git that runs a filter
driver is exactly that case), and each of them already promises that the
tree dies with the call. `DirectChildOnly` would be a WEAKER promise than
the one these call sites make today, so choosing it would be a behaviour
change, not a simplification.

## The plan, and when `output.py` may go

`adapters/process/output.py` is the LOCAL implementation of the bounded
spawn/capture/wait/termination mechanics. It is the thing the library
duplicates, so it is the thing that goes - but only when its LAST user is
gone. The order is therefore:

1. `SubprocessRunner` -> the library (the smallest surface: one call site,
   one merged stream, one port).
2. the git facade -> the library (three call sites, one mapping).
3. the search adapter -> the library, AND THEN `output.py` and the tests
   that only test it are dead and may be removed.

The mapping from the library's typed outcome to this application's
vocabulary (`End`, `ProcessOutcome.end`, the git facade's messages) is ONE
small adapter, and it is the same for all three migrations. It belongs in
`adapters/process`, next to the port it feeds, so that the git and tools
adapters keep importing it from there - the import contract already allows
`adapters.process.output` to both of them, and no contract has to change.

Every migration carries the same obligation: **real-process parity tests**.
The existing tests are the parity, and they must keep passing UNCHANGED -
the `ProcessOutcome` vocabulary, the CLI's messages, the tool results and the
git facade's error texts are contracts, and a migration that changes one of
them is not a migration.

## What this audit did NOT do

- It did not migrate anything. The three GO sites are separate issues, each
  with its own parity obligation.
- It did not touch the browser adapter, the shell policy, the permission
  modes, or anything in the host-security policy.
- It did not remove `output.py`, and it did not remove a single line of it:
  its users are still its users.
- It did not add a dependency, an abstraction layer or a runtime.
