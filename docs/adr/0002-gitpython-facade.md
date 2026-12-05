# ADR 0002 — the Git facade (GitPython adopted, then removed)

**Status:** superseded by its own amendment — no GitPython
**Date:** 2026-12-02, amended 2026-12-03

## Context

`review` needs a throwaway worktree of the user's HEAD with the uncommitted and
untracked work applied. The Rust reference did this with ad-hoc `git` calls and
had real defects: it deleted a colliding path, dereferenced untracked symlinks,
and counted changed files line-by-line.

The alternative to Git calls is a library. The candidates were:

| Option | Verdict |
|---|---|
| GitPython | Adopted in #53, then **removed** — see the amendment |
| pygit2 (libgit2) | Rejected in #53: native wheels, a second Git implementation with different semantics, and an unproven matrix across 3.12–3.15 × Linux/macOS/Windows |
| Hand-written subprocess | What the facade actually is |

## Decision (as adopted in #53)

GitPython is the facade, with a deliberately narrow division of labour:

- **GitPython's high-level API** for what it genuinely models: repository
  discovery (`Repo(…, search_parent_directories=True)`) and bare-repo rejection.
- **`Repo.git.execute`** — GitPython's *own* command wrapper, not a second one —
  for `worktree add/remove/prune`, binary `diff`, `apply`, NUL-delimited
  `ls-files`, and `add --intent-to-add`. #53 names these as having no faithful
  high-level equivalent, and explicitly forbids emulating intent-to-add with
  `IndexFile.add()`.
- **A `Repo` never leaves `adapters/git`.**
- **Filesystem materialisation stays stdlib.** No filesystem abstraction.

## Amendment (third and fourth review rounds): GitPython is gone

Two review rounds established that the decision above had stopped matching the
code, and then that it had stopped paying for itself.

**First**, the ADR described `Repo.git.execute` while the code called the
bounded runner directly — a `Git` object was built only for its
`working_dir`. The ADR was then corrected to say "discovery only".

**Then the review asked why a dependency existed for that.** The answer was
that it should not. Every command needs four things GitPython does not
provide — a deadline, a byte cap, a cancel flag, and an environment with the
`GIT_*` redirectors *removed* — so every command goes through
`adapters/process/output.py` regardless. Once that is true, `Repo()` was the
only remaining use, and `git rev-parse --show-toplevel`
`--is-bare-repository` `--absolute-git-dir` answer the same three questions in
three short calls.

**Removed:** `gitpython`, and with it `gitdb` and `smmap`. A dependency in
maintenance mode, kept alive for a discovery call, is not a trade-off worth
recording — it is a trade-off worth ending.

## What the facade is now

One module (`adapters/git/command.py`) over the shared bounded runner. It
applies five guarantees to every command, and each was a defect found in
review, covered by a test in `tests/python/test_git_facade.py`:

1. **No hooks.** `core.hooksPath` points at a private, empty directory, created
   once per process and removed at exit. `git worktree add` fires
   `post-checkout`.
2. **No filter drivers.** `filter.<name>.clean/smudge/process` are neutralised
   for every driver the repository configures, with `required=false` so a
   repository marking a driver required does not fail its own checkout. This is
   the one that matters most: reproduced, a plain `git worktree add` runs a
   configured smudge — and `review` prepares exactly such a worktree. The names
   are read with a split on the LAST dot, so a subsection may contain dots, and
   the discovery **fails closed**: a timeout, a cap or an unreadable config is
   a refusal, never "no filters here".
3. **No external diff, textconv or fsmonitor.** `--no-ext-diff`,
   `--no-textconv` after the subcommand, `core.fsmonitor=false`.
4. **No inherited redirectors.** `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`,
   `GIT_OBJECT_DIRECTORY` are **removed** from the child's environment, never
   pinned: pinning `GIT_INDEX_FILE` made `git worktree add` write through to
   the user's index and drop their staged entries (reproduced: 2 → 1). The
   environment goes to `Popen(env=…)`; `os.environ` is never swapped, because
   that is a process-global write racing every other subprocess.
5. **A deadline, a byte cap and the caller's cancel flag.** A cancelled review
   must stop its `git` before it deletes the worktree that command is using.

## Consequences

- The `git` executable is required — it always was.
- One fewer dependency pair, and no library whose object model has to be
  reasoned about at the boundary.
- `adapters/tools` may import `adapters/git`; the reverse is forbidden, and the
  import-linter contract says so.
- If discovery ever needs more than `rev-parse`, it is added to this module and
  nothing else.