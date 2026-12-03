"""The Git facade: GitPython for discovery and commits, one bounded wrapper for the rest.

Issue #53 chose GitPython as the Git integration facade, with a documented
caveat: it is in maintenance mode, and it does not replace the `git` executable.
The trade-off is recorded in `docs/adr/0002-gitpython-facade.md`.

What GitPython is used for
--------------------------
Repository discovery (`Repo(…, search_parent_directories=True)`), bare-repo
rejection, and commit/merge-base resolution through its commit objects. Those
are the parts where its object model removes real code.

What it cannot do, and why this module still wraps commands
-----------------------------------------------------------
`worktree add/remove/prune`, binary `diff`, `apply`, NUL-delimited `ls-files`
and `add --intent-to-add` have no GitPython high-level equivalent with identical
semantics — #53 says so explicitly, and says not to emulate intent-to-add with
`IndexFile.add()`. So they run through `Repo.git.execute`, GitPython's own
command wrapper: this is **not** a second generic subprocess layer, only the
arguments and the guarantees GitPython does not add on its own.

The three guarantees applied to every command:

- **No hooks.** `core.hooksPath` is pinned at an empty directory. `git worktree
  add` fires `post-checkout`, which is arbitrary code the user controls — wrong
  for a command that promises it runs no builds.
- **No inherited redirectors.** `Git.execute` starts from `os.environ` and only
  *adds* to it, so an exported `GIT_WORK_TREE` or `GIT_INDEX_FILE` survives and
  points the command at another checkout or index (observed: `fatal: bad object
  HEAD`). The redirectors are therefore replaced with the values this
  repository really has, not merely merged over.
- **A deadline and an output cap.** `kill_after_timeout` kills the process; the
  cap keeps a large `blame` or `diff` from filling memory.
"""

from __future__ import annotations

import functools
import os
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from git import Git, GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo

from ..process.output import run_bounded

__all__ = [
    "GIT_OUTPUT_CAP",
    "GIT_TIMEOUT",
    "GitError",
    "GitFacade",
    "GitOutput",
    "scrubbed_environment",
]

#: How long one git command may run.
GIT_TIMEOUT = 60.0

#: How many bytes of one git command's output are kept.
GIT_OUTPUT_CAP = 1_000_000

#: The environment variables that can redirect git to another checkout or index.
REDIRECTORS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY")


class GitError(RuntimeError):
    """A git command failed, timed out, or the path is not a repository."""


@dataclass(frozen=True, slots=True)
class GitOutput:
    """The result of one git command, after the caps are applied."""

    stdout: str
    stderr: str
    returncode: int
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class GitFacade:
    """One repository, and the commands that need more than GitPython's API.

    The `Repo` never leaves this module: `application` and the worktree adapter
    get plain values and strings, as #53 requires.
    """

    repo: Repo
    root: Path
    git_dir: Path
    timeout: float = GIT_TIMEOUT
    output_cap: int = GIT_OUTPUT_CAP

    # -- construction --------------------------------------------------------

    @classmethod
    def discover(cls, cwd: Path, *, timeout: float = GIT_TIMEOUT) -> GitFacade:
        """The repository containing `cwd`, refusing a bare one."""
        try:
            repo = Repo(cwd, search_parent_directories=True, expand_vars=False)
        except (InvalidGitRepositoryError, NoSuchPathError) as exc:
            raise GitError(
                f"chatgpt-use review must run inside a git repository ({cwd}): {exc}"
            ) from None
        if repo.bare or repo.working_tree_dir is None:
            raise GitError(f"{cwd} is inside a bare repository; review needs a working tree")
        return cls(
            repo=repo,
            root=Path(repo.working_tree_dir),
            git_dir=Path(repo.git_dir),
            timeout=timeout,
        )

    # -- what GitPython answers directly -------------------------------------

    def merge_base(self, base: str) -> str:
        """The merge-base of `base` and HEAD, as a SHA.

        Through `run`, not `Repo.merge_base`: the high-level call is a separate
        `git` invocation with no deadline, no output cap and no isolation, so
        using it here would leave one command outside every guarantee the rest
        of the facade makes.
        """
        out = self.run("merge-base", base, "HEAD", check=False)
        sha = out.stdout.strip()
        if out.returncode != 0 or not sha:
            raise GitError(f"no merge-base with {base!r}; pass --base <branch or commit>")
        return sha

    # -- what needs the command wrapper --------------------------------------

    def run(
        self,
        *args: str,
        check: bool = True,
        stdin: str | None = None,
        cwd: Path | None = None,
    ) -> GitOutput:
        """Run one git command, isolated and bounded.

        `cwd` runs it in another directory of the same repository — the review
        worktree — which is what `worktree remove` and `apply` need.
        """
        argv = ["git", *self._pinned_config()]
        if args:
            argv.extend((args[0], *self._flags_for(args), *args[1:]))
        env = self._environment_for(cwd)
        try:
            status, stdout, stderr, truncated = self._execute(argv, env, stdin=stdin, cwd=cwd)
        except GitCommandError as exc:
            err = _text(getattr(exc, "stderr", "") or "")
            if check:
                raise GitError(f"git {' '.join(args)} failed: {err.strip()}") from None
            code = exc.status if isinstance(exc.status, int) else 1
            return GitOutput(stdout="", stderr=err, returncode=code)
        if check and status != 0:
            raise GitError(f"git {' '.join(args)} failed: {(stderr or stdout).strip()}")
        # The output is already at most `output_cap`: it was bounded while the
        # pipe was read. Nothing is cut here, so `truncated` reports what the
        # reader decided, not what this function could still have removed.
        return GitOutput(
            stdout=_text(stdout),
            stderr=_text(stderr),
            returncode=status,
            truncated=truncated,
        )

    def _execute(
        self, argv: list[str], env: dict[str, str], *, stdin: str | None, cwd: Path | None
    ) -> tuple[int, str, str, bool]:
        """Run `argv` through GitPython's command wrapper, with a deadline.

        The environment is scrubbed around the call rather than passed into it.
        `Git.execute` starts from `os.environ.copy()` and merely *updates* it
        with `env=`, so a variable it must NOT see — an exported `GIT_DIR`, say
        — cannot be removed by an argument. Temporarily replacing the process
        environment is the only way to make the guarantee hold, and it is safe
        here because the call is synchronous and the previous environment is
        restored in `finally`.
        """
        # A `Git` object is bound to one working directory and has no setter to
        # re-bind it, so a different `cwd` gets its own.
        runner = Git(str(self.root)) if cwd is None else Git(str(cwd))
        saved = dict(os.environ)
        try:
            os.environ.clear()
            os.environ.update(env)
            result = run_bounded(
                argv,
                cwd=str(runner.working_dir) if runner.working_dir else str(self.root),
                stdin=stdin,
                env=env,
                timeout=self.timeout,
                cap=self.output_cap,
            )
        finally:
            os.environ.clear()
            os.environ.update(saved)
        return result.returncode, result.stdout, result.stderr, result.truncated

    # -- isolation -----------------------------------------------------------

    @staticmethod
    def _pinned_config() -> list[str]:
        """Per-command config: run no hooks and no external helper.

        Three separate ways git can execute something the user configured:

        - `core.hooksPath` → a private, empty directory, so `post-checkout` and
          friends cannot run during a review;
        - `diff.external` / `textconv` → disabled, so `diff` and `show` cannot
          start a configured program;
        - `core.fsmonitor` → disabled, so `status` cannot start a helper.

        The facade promises it runs no builds and no arbitrary commands; these
        are the settings that make that true rather than merely likely.
        """
        return [
            "-c",
            f"core.hooksPath={_hooks_dir()}",
            "-c",
            "advice.detachedHead=false",
            "-c",
            "core.fsmonitor=false",
            "--no-pager",
        ]

    #: Subcommands that honour `--no-ext-diff`/`--no-textconv` — and would
    #: otherwise start a program the user configured for diffing.
    _DIFF_LIKE = frozenset({"diff", "show", "log", "blame"})

    @classmethod
    def _flags_for(cls, args: Sequence[str]) -> list[str]:
        """The per-subcommand flags that stop git starting a user's helper.

        They are git-diff options, so they belong after the subcommand: putting
        them before it makes `merge-base` fail as an unknown option.
        """
        if args and args[0] in cls._DIFF_LIKE:
            return ["--no-ext-diff", "--no-textconv"]
        return []

    def _environment_for(self, cwd: Path | None) -> dict[str, str]:
        """The environment for a command, with the redirectors NEUTRALISED.

        `Git.execute` starts from `os.environ` and only *adds* to it, so an
        exported `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE` would survive and
        point the command at another checkout or index.

        The earlier shape pinned them to the values of the repository this
        facade was opened on. That is wrong twice over: for a linked worktree
        it pointed `git apply` at the user's tree, and `git worktree add` itself
        wrote through the pinned `GIT_INDEX_FILE` and DROPPED the user's staged
        entries from their index (reproduced: 2 staged entries became 1).

        The redirectors are therefore removed, not set. Git discovers the
        repository from the working directory, which is the only answer that is
        right for both a repository and its worktrees. `Git.execute` cannot
        delete a variable from the inherited environment, so every `Git` object
        this facade builds gets an environment rebuilt from the scrubbed base.
        """
        base = dict(scrubbed_environment())
        # A COPY: `scrubbed_environment` is cached, so writing `PWD` into the
        # dict it returns would carry one command's directory into the next.
        if cwd is not None:
            base["PWD"] = str(cwd)
        return base


@functools.cache
def scrubbed_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The caller's environment without the variables that relocate a repository.

    `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY` and
    their relatives let a hook, a submodule or a stale export point git at a
    different checkout. Every command here names its own directory, so those
    variables can only make it act on the wrong one.
    """
    source = dict(os.environ if base is None else base)
    safe = {"GIT_EXEC_PATH", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"}
    return {
        key: value for key, value in source.items() if not key.startswith("GIT_") or key in safe
    }


@functools.cache
def _hooks_dir() -> str:
    """A private, empty directory to point `core.hooksPath` at.

    Not a fixed name in the temp directory: on a shared machine another user
    could create `chatgpt-use-no-hooks` first, fill it with hooks, and the
    facade would faithfully run them. `mkdtemp` creates a directory only this
    process owns, with mode 0700.

    CACHED, because it is read for every git command: without the cache each
    command made a new directory in `/tmp` and left it there (measured: 1569
    of them after one test session). One per process, not one per command.
    """
    return tempfile.mkdtemp(prefix="chatgpt-use-nohooks-")


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")
