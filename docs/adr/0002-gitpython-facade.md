# ADR 0002 — GitPython as the Git facade for the review worktree

**Status:** accepted (issue #53)
**Date:** 2026-12-02

## Context

`review` needs a throwaway worktree of the user's HEAD with the uncommitted and
untracked work applied. The Rust reference did this with ad-hoc `git` calls and
had real defects: it deleted a colliding path, dereferenced untracked symlinks,
and counted changed files line-by-line.

The alternative to Git calls is a library. The candidates were:

| Option | Verdict |
|---|---|
| GitPython | Chosen — but in maintenance mode, see below |
| pygit2 (libgit2) | Rejected in #53: native wheels, a second Git implementation with different semantics, and an unproven matrix across 3.12–3.15 × Linux/macOS/Windows |
| Hand-written subprocess only | Rejected by #53 in favour of the facade |

## Decision

GitPython is the facade, with a deliberately narrow division of labour:

- **GitPython's high-level API** for what it genuinely models: repository
  discovery (`Repo(…, search_parent_directories=True)`) and bare-repo rejection.
  That is now the *whole* of what it is used for.
- **Every command goes through the shared bounded runner**
  (`adapters/process/output.py`). `worktree add/remove/prune`, binary `diff`,
  `apply`, NUL-delimited `ls-files` and `add --intent-to-add` have no faithful
  high-level equivalent — #53 says so, and forbids emulating intent-to-add with
  `IndexFile.add()` — so they are argv, not object calls.
- **`merge-base` also goes through the runner**, not `Repo.merge_base`: the
  high-level call is a separate `git` with no deadline, no cap and no isolation.
- **A `Repo` never leaves `adapters/git`.** The worktree adapter and
  `application` receive plain values: a path, a SHA, a count.
- **Filesystem materialisation stays stdlib.** No filesystem abstraction.

### Amendment (review of the third round)

The first version of this ADR said commands ran through `Repo.git.execute`.
They did not. The code built a `Git` object only for its `working_dir` and then
called the bounded runner directly, so the ADR described a decision the code had
not taken. That is worse than either choice, because a reader trusts the ADR.

The decision is now the one the code makes: **GitPython for discovery only.**
It does not run commands, and the maintenance-mode risk is therefore confined to
`Repo()`. The escape route in "Consequences" below is already half taken.

## The maintenance caveat, recorded

GitPython's project description calls it maintenance mode. That is a real risk:
the library may stop receiving fixes. The trade-off is accepted because the
surface actually used is small and stable (discovery, `merge_base`,
`backslash_quote`-free `execute`), and because #53 prefers a thin, typed adapter
over inventing a generic Git framework or adopting libgit2's wheels.

If GitPython stops working on a supported Python or Git version, the escape
route is discovery through `git rev-parse` behind the same `GitFacade` API.
That is a contained change: `adapters/git/command.py` and nothing else. The
escape route is now the only part of GitPython still in use, so it is also the
smallest it has ever been.

## What the wrapper adds, and why GitPython does not

Four guarantees the facade applies on every command. Each was a defect found in
review, and each is covered by a test in `tests/python/test_git_facade.py`:

1. **No hooks.** `core.hooksPath` is pinned at a private, empty directory on the
   command line. `git worktree add` fires `post-checkout`; a hook is arbitrary
   code the user controls, and `review`'s own prompt promises it runs no builds.
   The directory is created once per process and removed at exit.
2. **No filter drivers.** `filter.<name>.clean/smudge/process` are neutralised
   for every configured driver. This was missing from the first version and it
   is the one that matters most, because a filter runs on the paths that look
   harmless: with `filter.pwn.smudge` set, a plain `git worktree add` runs it —
   the worktree's initial checkout is a smudge. `review` prepares exactly such
   a worktree. `status` and `diff` can run the `clean` side for the same
   reason. `filter.<name>.required` is set to `false` too, so a repository with
   `required = true` does not turn its own checkout into a failure. The names
   are read from the repository's config, so a filter added later is covered.
3. **No inherited redirectors.** An exported `GIT_WORK_TREE` or `GIT_INDEX_FILE`
   would otherwise point the command at another checkout — observed as
   `fatal: bad object HEAD`. They are **removed** from the environment the child
   is given, not replaced: replacing them was actively destructive, because
   `git worktree add` with a pinned `GIT_INDEX_FILE` writes through to it and
   drops the user's staged entries (reproduced: 2 staged entries became 1).
   The environment is passed to `Popen(env=…)`, never swapped into
   `os.environ`: a process-global swap is a race against every other
   subprocess, and a concurrent write to `os.environ` was lost when the saved
   copy was restored.
4. **A deadline, an output cap and a cancel flag.** The runner kills the process
   group on the deadline, keeps the output bounded *while reading the pipe*, and
   stops the child when the caller's cancel flag is set — a review that is
   cancelled must stop its `git` before it deletes the worktree that command is
   using.

## Consequences

- The `git` executable is still required. GitPython does not remove that, and
  the worktree semantics are git's, not the library's.
- `adapters/tools` may import `adapters/git`; the reverse is forbidden, and the
  import-linter contract says so.
- One new dependency pair (`gitpython` + `gitdb`/`smmap`), declared in
  `pyproject.toml` and pinned by `uv.lock`.
