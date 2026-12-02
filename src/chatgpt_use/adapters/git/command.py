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

import contextlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from git import Git, GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo

__all__ = [
    "GIT_OUTPUT_CAP",
    "GIT_TIMEOUT",
    "GitError",
    "GitFacade",
    "GitOutput",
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
        """The merge-base of `base` and HEAD, as a SHA."""
        try:
            commits = self.repo.merge_base(base, "HEAD")
        except (GitCommandError, ValueError) as exc:
            raise GitError(f"no merge-base with {base!r}: {exc}") from None
        if not commits:
            raise GitError(f"no merge-base with {base!r}; pass --base <branch or commit>")
        return commits[0].hexsha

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
        argv = ["git", *self._pinned_config(), *args]
        env = self._pinned_environment()
        try:
            status, stdout, stderr = self._execute(argv, env, stdin=stdin, cwd=cwd)
        except GitCommandError as exc:
            err = _text(getattr(exc, "stderr", "") or "")
            if check:
                raise GitError(f"git {' '.join(args)} failed: {err.strip()}") from None
            code = exc.status if isinstance(exc.status, int) else 1
            return GitOutput(stdout="", stderr=err, returncode=code)
        out, cut_out = _cap(_text(stdout), self.output_cap)
        err, cut_err = _cap(_text(stderr), self.output_cap)
        if check and status != 0:
            raise GitError(f"git {' '.join(args)} failed: {(err or out).strip()}")
        return GitOutput(stdout=out, stderr=err, returncode=status, truncated=cut_out or cut_err)

    def _execute(
        self, argv: list[str], env: dict[str, str], *, stdin: str | None, cwd: Path | None
    ) -> Any:
        """Run `argv` through GitPython's command wrapper, with a deadline.

        A `Git` object is bound to one working directory and cannot be re-bound
        (`working_dir` has no setter), so a different `cwd` gets its own.
        """
        runner = self.repo.git if cwd is None else Git(str(cwd))
        if cwd is not None:
            runner.update_environment(**self._pinned_environment())
        if stdin is None:
            return runner.execute(
                argv,
                env=env,
                with_extended_output=True,
                kill_after_timeout=self.timeout,
                # GitPython strips one trailing newline by default. A patch is
                # byte-exact: a stripped final newline makes `git apply` report
                # "corrupt patch", so keep git's output as it is.
                strip_newline_in_stdout=False,
            )
        return self._execute_with_stdin(runner, argv, env, stdin)

    def _execute_with_stdin(
        self, runner: Git, argv: list[str], env: dict[str, str], stdin: str
    ) -> Any:
        """A command that reads stdin (a patch), fed from a temp file."""
        handle, name = tempfile.mkstemp(suffix=".patch")
        try:
            with os.fdopen(handle, "wb") as write:
                write.write(stdin.encode("utf-8"))
            with open(name, "rb") as read:
                return runner.execute(  # type: ignore[call-overload]
                    argv,
                    istream=read,
                    env=env,
                    with_extended_output=True,
                    kill_after_timeout=self.timeout,
                    strip_newline_in_stdout=False,
                )
        finally:
            with contextlib.suppress(OSError):
                os.unlink(name)

    # -- isolation -----------------------------------------------------------

    @staticmethod
    def _pinned_config() -> list[str]:
        """Per-command config: no hooks, and no detached-HEAD advice noise."""
        return [
            "-c",
            f"core.hooksPath={_empty_hooks_dir()}",
            "-c",
            "advice.detachedHead=false",
        ]

    def _pinned_environment(self) -> dict[str, str]:
        """The redirectors, set to THIS repository's real locations.

        Not a merge: `Git.execute` starts from `os.environ` and updates it, so
        the only way to neutralise an exported `GIT_WORK_TREE` is to name the
        right one.
        """
        common = Path(self.repo.common_dir)
        return {
            "GIT_DIR": str(self.git_dir),
            "GIT_WORK_TREE": str(self.root),
            "GIT_INDEX_FILE": str(self.git_dir / "index"),
            "GIT_OBJECT_DIRECTORY": str(common / "objects"),
        }


def _empty_hooks_dir() -> str:
    """A directory with no hooks, shared per process."""
    directory = Path(tempfile.gettempdir()) / "chatgpt-use-no-hooks"
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")


def _cap(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True
