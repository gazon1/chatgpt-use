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
  discovery (`Repo(…, search_parent_directories=True)`), bare-repo rejection,
  and merge-base resolution through commit objects.
- **`Repo.git.execute`** — GitPython's *own* command wrapper, not a second one —
  for `worktree add/remove/prune`, binary `diff`, `apply`, NUL-delimited
  `ls-files`, and `add --intent-to-add`. #53 names these as having no faithful
  high-level equivalent, and explicitly forbids emulating intent-to-add with
  `IndexFile.add()`.
- **A `Repo` never leaves `adapters/git`.** The worktree adapter and
  `application` receive plain values: a path, a SHA, a count.
- **Filesystem materialisation stays stdlib.** No filesystem abstraction.

## The maintenance caveat, recorded

GitPython's project description calls it maintenance mode. That is a real risk:
the library may stop receiving fixes. The trade-off is accepted because the
surface actually used is small and stable (discovery, `merge_base`,
`backslash_quote`-free `execute`), and because #53 prefers a thin, typed adapter
over inventing a generic Git framework or adopting libgit2's wheels.

If GitPython stops working on a supported Python or Git version, the escape
route is the same surface with plain `subprocess` behind the same `GitFacade`
API. That is a contained change: `adapters/git/command.py` and nothing else.

## What the wrapper adds, and why GitPython does not

Three guarantees the facade applies on every command. Each was a defect found in
review, and each is covered by a test in `tests/python/test_git_facade.py`:

1. **No hooks.** `core.hooksPath` is pinned at an empty directory on the command
   line. `git worktree add` fires `post-checkout`; a hook is arbitrary code the
   user controls, and `review`'s own prompt promises it runs no builds.
2. **No inherited redirectors.** `Git.execute` starts from `os.environ` and only
   *adds* to it, so an exported `GIT_WORK_TREE` or `GIT_INDEX_FILE` survives and
   points the command at another checkout — observed as `fatal: bad object
   HEAD`. The facade therefore *replaces* `GIT_DIR`, `GIT_WORK_TREE`,
   `GIT_INDEX_FILE` and `GIT_OBJECT_DIRECTORY` with this repository's real
   values, rather than merging over them.
3. **A deadline and an output cap.** `kill_after_timeout` kills the process; the
   cap keeps a large `blame` or `diff` from filling memory. GitPython's default
   of stripping a trailing newline is disabled: it made `git apply` report
   "corrupt patch".

## Consequences

- The `git` executable is still required. GitPython does not remove that, and
  the worktree semantics are git's, not the library's.
- `adapters/tools` may import `adapters/git`; the reverse is forbidden, and the
  import-linter contract says so.
- One new dependency pair (`gitpython` + `gitdb`/`smmap`), declared in
  `pyproject.toml` and pinned by `uv.lock`.
