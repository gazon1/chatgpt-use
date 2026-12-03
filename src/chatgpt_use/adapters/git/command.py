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

import atexit
import os
import shutil
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from git import InvalidGitRepositoryError, NoSuchPathError, Repo

from ..process.output import ProcessResult, run_bounded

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


@dataclass(slots=True)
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
    #: The caller's cancel flag. Set it and the `git` child is killed, not
    #: merely stopped being awaited — a review that is cancelled deletes its
    #: worktree in `finally`, and a `git` still holding that directory would
    #: be racing the removal.
    cancelled: threading.Event | None = None
    #: The filter drivers this repository configures. Discovered once, on the
    #: first command: it is a config read, and every command needs the same
    #: answer. Guarded because a remote MCP server runs tools in parallel.
    #:
    #: `compare=False`: it is a cache of the repository's config, not part of
    #: what makes two facades the same one.
    _filters: tuple[str, ...] | None = field(default=None, compare=False, repr=False)

    # -- construction --------------------------------------------------------

    @classmethod
    def discover(
        cls,
        cwd: Path,
        *,
        timeout: float = GIT_TIMEOUT,
        cancelled: threading.Event | None = None,
    ) -> GitFacade:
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
            cancelled=cancelled,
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

        `cancelled` is the caller's flag: a review that is stopped must stop
        the `git` it started too, or the worktree it is about to delete is
        still in use by a command nobody is waiting for any more.
        """
        # The config options are global, so they come before the subcommand;
        # the diff flags belong to the subcommand, so they come after it.
        argv = ["git", *self._config_for(args)]
        if args:
            argv.extend((args[0], *self._flags_for(args), *args[1:]))
        result = self._execute(argv, stdin=stdin, cwd=cwd)
        if result.stopped and check:
            # A stopped command has a partial answer at best; a caller that
            # asked for a result must not be handed one as if it were complete.
            raise GitError(f"git {' '.join(args)} was cancelled")
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise GitError(f"git {' '.join(args)} failed: {detail}")
        # The output is already at most `output_cap`: it was bounded while the
        # pipe was read. Nothing is cut here, so `truncated` reports what the
        # reader decided, not what this function could still have removed.
        return GitOutput(
            stdout=_text(result.stdout),
            stderr=_text(result.stderr),
            returncode=result.returncode,
            truncated=result.truncated,
        )

    def _execute(self, argv: list[str], *, stdin: str | None, cwd: Path | None) -> ProcessResult:
        """Run `argv` with the scrubbed environment, a deadline and a cancel flag.

        The environment is PASSED to the child, never swapped into `os.environ`.
        An earlier version replaced the process environment for the duration of
        the call, which was wrong in two ways: with GitPython's `execute` it was
        the only way to *remove* an inherited `GIT_DIR`, but it is a
        process-global write, so a concurrent subprocess — the shell, ripgrep,
        another git command — could start inside the window and inherit an
        environment nobody meant for it, and a concurrent `os.environ` write
        could be lost when the saved copy was restored.

        `subprocess.Popen(env=…)` takes the environment of the CHILD only, so
        the same guarantee costs nothing and races nothing. That is why git no
        longer computes a `Git` object for its working directory: `cwd` says
        where the child runs, and GitPython is not in this path at all.
        """
        return run_bounded(
            argv,
            cwd=str(cwd or self.root),
            stdin=stdin,
            env=self._environment_for(cwd),
            timeout=self.timeout,
            cancelled=self.cancelled,
            cap=self.output_cap,
        )

    # -- isolation -----------------------------------------------------------

    def _config_for(self, args: Sequence[str]) -> list[str]:
        """Per-command config: run no hooks, no helper, no filter driver.

        Every way `git` can be made to execute something the user configured:

        - `core.hooksPath` → a private, empty directory, so `post-checkout` and
          friends cannot run during a review;
        - `diff.external` / `textconv` → `--no-ext-diff`/`--no-textconv` after
          the subcommand, so `diff` and `show` cannot start a configured
          program;
        - `core.fsmonitor` → disabled, so `status` cannot start a helper;
        - **`filter.<name>.clean/smudge/process`** → neutralised, which is the
          one that matters most and was missing.

        A filter driver is worse than the others because it runs on the paths
        that LOOK harmless. Reproduced before this was added: with
        `filter.pwn.smudge` set to a command, a plain `git worktree add` ran
        it, because the worktree's initial checkout is a smudge. `review`
        prepares exactly such a worktree, so `review` ran user code — the one
        thing this facade promises not to do. `status` and `diff` can run the
        `clean` side for the same reason.

        Setting the three commands to the empty string disables each one;
        `required=false` only lowers `filter.<name>.required`, so a repository
        with `required = true` does not turn its own checkout into a failure.
        The names are read from the repository's own config, so a filter the
        user adds later is covered without this list changing.
        """
        config = [
            "-c",
            f"core.hooksPath={_hooks_dir()}",
            "-c",
            "advice.detachedHead=false",
            "-c",
            "core.fsmonitor=false",
            "--no-pager",
        ]
        for name in self._filter_names():
            config.extend(
                [
                    "-c",
                    f"filter.{name}.clean=",
                    "-c",
                    f"filter.{name}.smudge=",
                    "-c",
                    f"filter.{name}.process=",
                    "-c",
                    f"filter.{name}.required=false",
                ]
            )
        return config

    def _filter_names(self) -> tuple[str, ...]:
        """The filter drivers this repository configures, cached per facade."""
        with _FILTERS_LOCK:
            if self._filters is None:
                self._filters = _configured_filters(self.root, self._environment_for(None))
            return self._filters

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


#: Guards the lazy discovery of the filter names, and the hooks directory.
_FILTERS_LOCK = threading.Lock()

#: The hooks directory this process points `core.hooksPath` at, and its cleanup.
_HOOKS_DIR: str | None = None


def scrubbed_environment(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """The caller's environment without the variables that relocate a repository.

    `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY` and
    their relatives let a hook, a submodule or a stale export point git at a
    different checkout. Every command here names its own directory, so those
    variables can only make it act on the wrong one.

    Deliberately NOT cached. It used to be, keyed on the base mapping, which
    made the dict a shared object: a caller that wrote one key into it (`PWD`,
    which is exactly what the environment build does) changed the answer for
    every later command. Reading `os.environ` and copying it is a handful of
    microseconds, and correctness beats that.
    """
    source = dict(os.environ if base is None else base)
    safe = {"GIT_EXEC_PATH", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"}
    return {
        key: value for key, value in source.items() if not key.startswith("GIT_") or key in safe
    }


def _hooks_dir() -> str:
    """A private, empty directory to point `core.hooksPath` at.

    Not a fixed name in the temp directory: on a shared machine another user
    could create `chatgpt-use-no-hooks` first, fill it with hooks, and the
    facade would faithfully run them. `mkdtemp` creates a directory only this
    process owns, with mode 0700.

    Created once per process and REMOVED when the process ends, which is the
    difference between a lifecycle and a leak: the first version created one
    per command and left them behind (measured: 1569 directories after one test
    session), and the second created one per process but still never removed
    it. `atexit` also runs for the ordinary exit of `mcp` and `review`, so the
    directory does not survive the command that made it.
    """
    global _HOOKS_DIR
    with _FILTERS_LOCK:
        if _HOOKS_DIR is None:
            _HOOKS_DIR = tempfile.mkdtemp(prefix="chatgpt-use-nohooks-")
            atexit.register(_remove_hooks_dir)
        return _HOOKS_DIR


def _remove_hooks_dir() -> None:
    """Remove the hooks directory, if one was made."""
    if _HOOKS_DIR is not None:
        shutil.rmtree(_HOOKS_DIR, ignore_errors=True)


def _configured_filters(root: Path, env: Mapping[str, str]) -> tuple[str, ...]:
    """The filter driver names this repository configures.

    Read with the same scrubbed environment as every other command, and with
    the hooks pointed at the empty directory, so asking the question cannot run
    anything. A failure to read the config is not fatal: an empty answer means
    "no filter to neutralise", which is the safe reading for a repository with
    no config to read.
    """
    result = run_bounded(
        ["git", "config", "--get-regexp", r"^filter\..*\.(clean|smudge|process)$"],
        cwd=str(root),
        env=dict(env),
        timeout=GIT_TIMEOUT,
        cap=64_000,
    )
    if result.returncode != 0:
        # Exit 1 is "no match", which is the common case: no filters at all.
        return ()
    names: set[str] = set()
    for line in result.stdout.splitlines():
        key = line.split(" ", 1)[0]
        parts = key.split(".")
        if len(parts) >= 3 and parts[0] == "filter":
            names.add(parts[1])
    return tuple(sorted(names))


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")
