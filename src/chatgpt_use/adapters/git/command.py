"""The Git facade: the one place `git` runs, and nothing else.

**No GitPython.** Issue #53 chose it as the integration facade, and two rounds
of review showed the choice had stopped paying for itself: every command goes
through the bounded runner anyway (for the deadline, the output cap, the
environment and the cancel flag, none of which GitPython provides), so the
library was left doing repository discovery — a job `git rev-parse` does in one
short call. It is gone, and with it a dependency pair (`gitpython` + `gitdb` +
`smmap`) whose only remaining use was `Repo()`. `docs/adr/0002-gitpython-facade.md`
records the reversal.

Why the facade exists at all: `git` is a program that runs arbitrary code the
user configured. Hooks, diff drivers, textconv and filter drivers all let a
repository start commands, and `review` checks a worktree out of the user's
repository. So every command goes through one wrapper that applies:

- **No hooks.** `core.hooksPath` points at a private, empty directory.
- **No filter drivers.** `filter.<name>.clean/smudge/process` are neutralised
  for every driver the repository configures. A filter runs on the paths that
  look harmless: a plain `git worktree add` smudges, and `review` prepares
  exactly such a worktree.
- **No external diff or textconv, and no fsmonitor.** `--no-ext-diff`,
  `--no-textconv` and `core.fsmonitor=false`.
- **No inherited redirectors.** `GIT_DIR` and friends are REMOVED from the
  child's environment, never pinned: pinning `GIT_INDEX_FILE` made `git
  worktree add` write through to the user's index and drop their staged
  entries (reproduced: 2 staged entries became 1).
- **A deadline, a byte cap and the caller's cancel flag**, from
  `adapters/process/output.py`.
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

from ..process.output import End, ProcessResult, run_bounded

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

#: How much of a short answer (`rev-parse`, `config --get-regexp`) is kept.
#: Small on purpose: these are a line or a list of keys, so a cap that cannot
#: be reached is a cap whose truncation actually means something.
DISCOVERY_CAP = 64_000


class GitError(RuntimeError):
    """A git command failed, timed out, or the path is not a repository."""


@dataclass(frozen=True, slots=True)
class GitOutput:
    """The result of one git command, after the caps are applied."""

    stdout: str
    stderr: str
    returncode: int
    #: The BYTE CAP was hit. One meaning, like `ProcessResult.truncated`: a
    #: held pipe is a different fact and must not be reported as this one.
    truncated: bool = False
    #: The output is a PREFIX, for any reason (cap or held pipe). What a caller
    #: that hands the text on needs, because either is an incomplete answer.
    partial: bool = False


@dataclass(slots=True)
class GitFacade:
    """One repository: where it is, and the commands the tools run.

    The `Repo` never leaves this module: `application` and the worktree adapter
    get plain values and strings, as #53 requires.
    """

    root: Path
    git_dir: Path
    timeout: float = GIT_TIMEOUT
    output_cap: int = GIT_OUTPUT_CAP
    #: The DEFAULT cancel flag for this facade, if it was built with one. The
    #: flag belongs to a CALL, not to the repository: one facade is cached and
    #: reused for every git tool in a conversation, so storing the first call's
    #: event here made every later call poll a flag nobody would set (review
    #: R7). Set it and the `git` child is killed, not merely stopped being
    #: awaited — a review that is cancelled deletes its worktree in `finally`,
    #: and a `git` still holding that directory would be racing the removal.
    #: Per-call flags are passed to `run` and override this.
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
        """The repository containing `cwd`, refusing a bare one.

        Three `git rev-parse` calls through the same bounded runner every other
        command uses: `--show-toplevel` finds the working tree (walking up),
        `--is-bare-repository` answers the one question that makes a worktree
        meaningless, and `--absolute-git-dir` names the metadata directory.
        """
        env = dict(scrubbed_environment())
        # Bare FIRST: a bare repository has no working tree, so
        # `--show-toplevel` fails there and would be reported as "not a
        # repository" — which is the wrong answer to give about a real one.
        bare = cls._probe(["rev-parse", "--is-bare-repository"], cwd, env, timeout, cancelled)
        if bare.returncode != 0:
            raise GitError(f"chatgpt-use review must run inside a git repository ({cwd})")
        if bare.stdout.strip() == "true":
            raise GitError(f"{cwd} is inside a bare repository; review needs a working tree")
        top = cls._probe(["rev-parse", "--show-toplevel"], cwd, env, timeout, cancelled)
        if top.returncode != 0 or not top.stdout.strip():
            raise GitError(f"chatgpt-use review must run inside a git repository ({cwd})")
        root = Path(top.stdout.strip())
        found = cls._probe(["rev-parse", "--absolute-git-dir"], root, env, timeout, cancelled)
        return cls(
            root=root,
            git_dir=Path(found.stdout.strip() or root / ".git"),
            timeout=timeout,
            cancelled=cancelled,
        )

    @staticmethod
    def _probe(
        args: Sequence[str],
        cwd: Path,
        env: Mapping[str, str],
        timeout: float,
        cancelled: threading.Event | None,
    ) -> ProcessResult:
        """An unisolated short question, before a facade exists to isolate with.

        Discovery has to answer before the facade can apply its config, so
        these three calls cannot use `run` yet. They are read-only, they name
        their own directory, and they go through the bounded runner with the
        scrubbed environment — which is the whole guarantee they need.
        """
        return run_bounded(
            ["git", *args],
            cwd=str(cwd),
            env=dict(env),
            timeout=timeout,
            cancelled=cancelled,
            cap=DISCOVERY_CAP,
        )

    # -- questions the facade answers ----------------------------------------

    def merge_base(self, base: str, *, cancelled: threading.Event | None = None) -> str:
        """The merge-base of `base` and HEAD, as a SHA.

        Through `run`, so it has the deadline, the cap, the cancel flag and the
        isolation every other command gets. The flag is the CALL's, like every
        other command's: preparing a worktree starts here, so a cancellation
        has to reach this child too (review R8).
        """
        out = self.run("merge-base", base, "HEAD", check=False, cancelled=cancelled)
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
        cancelled: threading.Event | None = None,
    ) -> GitOutput:
        """Run one git command, isolated and bounded.

        `cwd` runs it in another directory of the same repository — the review
        worktree — which is what `worktree remove` and `apply` need.

        `cancelled` is the caller's flag for THIS call: a review that is
        stopped must stop the `git` it started too, or the worktree it is
        about to delete is still in use by a command nobody is waiting for any
        more. It overrides the facade's default, so the cached facade carries
        no call's state.
        """
        # The config options are global, so they come before the subcommand;
        # the diff flags belong to the subcommand, so they come after it.
        argv = ["git", *self._config_for(args, cancelled)]
        if args:
            argv.extend((args[0], *self._flags_for(args), *args[1:]))
        result = self._execute(argv, stdin=stdin, cwd=cwd, cancelled=cancelled)
        if result.end in (End.cancelled, End.timed_out) and check:
            # We killed it: there is no answer to report, only the fact that
            # there is none. A CAP is different — the child produced output and
            # the text is a real prefix of it, which is what `truncated` says,
            # so that case still returns a result.
            raise GitError(f"git {' '.join(args)} was {result.end.value.replace('_', ' ')}")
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
            partial=result.partial,
        )

    def _execute(
        self,
        argv: list[str],
        *,
        stdin: str | None,
        cwd: Path | None,
        cancelled: threading.Event | None = None,
    ) -> ProcessResult:
        """Run `argv` with the scrubbed environment, a deadline and a cancel flag.

        The environment is PASSED to the child, never swapped into `os.environ`.
        An earlier version replaced the process environment for the duration of
        the call, which was wrong: it was the only way to REMOVE a variable
        the only way to *remove* an inherited `GIT_DIR`, but it is a
        process-global write, so a concurrent subprocess — the shell, ripgrep,
        another git command — could start inside the window and inherit an
        environment nobody meant for it, and a concurrent `os.environ` write
        could be lost when the saved copy was restored.

        `subprocess.Popen(env=…)` takes the environment of the CHILD only, so
        the same guarantee costs nothing and races nothing. That is why git no
        longer computes a `Git` object for its working directory: `cwd` says
        where the child runs; no library sits in this path at all.
        """
        return run_bounded(
            argv,
            cwd=str(cwd or self.root),
            stdin=stdin,
            env=self._environment_for(cwd),
            timeout=self.timeout,
            # The CALL's flag, falling back to the facade's own default.
            cancelled=cancelled if cancelled is not None else self.cancelled,
            cap=self.output_cap,
        )

    # -- isolation -----------------------------------------------------------

    def _config_for(
        self, args: Sequence[str], cancelled: threading.Event | None = None
    ) -> list[str]:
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
        for name in self._filter_names(cancelled):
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

    def _filter_names(self, cancelled: threading.Event | None = None) -> tuple[str, ...]:
        """The filter drivers this repository configures, cached per facade.

        `cancelled` is THIS call's flag, like `run`'s: the ANSWER is cached
        (it is a config read, the same for every command), but the flag that
        stops the read is not. It is read on the first git command of a
        conversation, which is exactly a point where a cancellation has to
        still reach the child.
        """
        with _FILTERS_LOCK:
            if self._filters is None:
                self._filters = _configured_filters(
                    self.root, self._environment_for(None), cancelled=cancelled
                )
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
    # The redirectors that relocate a REPOSITORY or its INDEX are removed; these
    # four are kept, because each names something the caller legitimately owns:
    # where git's own executable lives, whether the machine-wide config applies,
    # whether a credential prompt may block, and which config files to read.
    # `GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM` relocate CONFIG, not the
    # repository — and any filter driver they name is neutralised by
    # `_config_for`, which reads the same files. Keeping them is also what lets
    # a test isolate itself from the machine it happens to run on.
    safe = {
        "GIT_EXEC_PATH",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_TERMINAL_PROMPT",
    }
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
    """Remove the hooks directory, if one was made.

    The path is forgotten as well as the directory: a cached path to a
    directory that is gone is a dead `core.hooksPath`, and the next command
    would point git at it. Forgetting it makes the next `_hooks_dir()` make a
    fresh one.
    """
    global _HOOKS_DIR
    if _HOOKS_DIR is not None:
        shutil.rmtree(_HOOKS_DIR, ignore_errors=True)
        _HOOKS_DIR = None


def _configured_filters(
    root: Path, env: Mapping[str, str], *, cancelled: threading.Event | None = None
) -> tuple[str, ...]:
    """The filter driver names this repository configures.

    **This fails CLOSED.** An earlier version treated any non-zero exit as
    "no filters here", which folded four different facts into one: exit 1 is
    `git config --get-regexp` saying there is no match, but a timeout, a cap
    and an unreadable config exit non-zero too — and in all three cases the
    facade went on to check out a worktree with the user's filter drivers
    possibly still active. That is the exact promise this module makes, so an
    unknown answer is a refusal, not an empty list.

    The exit status alone cannot tell the cases apart, so the result is read
    the way the runner reports it: `stopped`/`partial` mean the answer is
    incomplete no matter what the status says, and only status 1 with complete
    output is a real "no filters".
    """
    result = run_bounded(
        ["git", "config", "--get-regexp", r"^filter\..*\.(clean|smudge|process)$"],
        cwd=str(root),
        env=dict(env),
        timeout=GIT_TIMEOUT,
        cancelled=cancelled,
        cap=DISCOVERY_CAP,
    )
    if result.stopped or result.partial:
        raise GitError(
            "cannot list the repository's filter drivers: the config read was "
            f"interrupted ({result.end.value}), and checking out with a filter "
            "possibly active would run the user's command"
        )
    if result.end is End.timed_out:
        raise GitError("cannot list the repository's filter drivers: the config read timed out")
    if result.returncode not in (0, 1):
        raise GitError(
            "cannot list the repository's filter drivers: "
            f"`git config --get-regexp` exited {result.returncode}: "
            f"{(result.stderr or result.stdout).strip()}"
        )
    # Exit 1 with a complete read is the documented "no match".
    if result.returncode == 1:
        return ()
    names: set[str] = set()
    for line in result.stdout.splitlines():
        key = line.split(" ", 1)[0]
        if not key.startswith("filter."):
            continue
        # Split on the LAST dot, not the first and not the second: a
        # subsection may contain dots (`filter.lfs.big.clean`) and the driver
        # name is everything between `filter.` and the final keyword.
        name, _, keyword = key[len("filter.") :].rpartition(".")
        if name and keyword in ("clean", "smudge", "process"):
            names.add(name)
    return tuple(sorted(names))


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value or "")
