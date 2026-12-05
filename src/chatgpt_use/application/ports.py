"""The ports `application` needs for the things it must not own.

Issue #17 fixes the boundary: "Application workflows depend on explicit ports;
concrete browser, filesystem, subprocess, git-worktree and MCP wiring stays in
adapters/composition." These are the four ports that sentence needs, and each is
here because there is a concrete second implementation (the tests) — not to
build a framework.

`ToolExecutor` deliberately does NOT live here: it is an adapter, and the agent
loop receives it as a plain callable.

The port modules are imported by the adapters that implement them, which is
why `application` may not import an adapter but an adapter may import the port
it satisfies. `ports` itself imports nothing from the project.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

__all__ = [
    "AuthTokenStore",
    "ProcessOutcome",
    "ProcessRunner",
    "ReviewWorkspace",
    "ReviewWorkspacePort",
]


@dataclass(frozen=True, slots=True)
class ReviewWorkspace:
    """A throwaway checkout: where it is, and what it holds.

    `repo` and `dir` are paths the workspace implementation owns; `application`
    only passes `dir` to the tool executor and later hands the value back to
    `cleanup`.
    """

    dir: Path
    merge_base: str
    changed_files: int
    #: Untracked entries that were NOT carried into the worktree, and why.
    #:
    #: They are skipped on purpose — an outward symlink would let the reviewer
    #: read a file outside the repository, and a FIFO or a device node is not
    #: reviewable content — but a worktree that is quietly smaller than the
    #: working tree makes the review claim coverage it does not have. Empty
    #: means the worktree holds everything the repository does.
    excluded: tuple[str, ...] = ()
    #: The paths the change touches, repo-relative.
    #:
    #: The COUNT told the user how much changed; the NAMES tell the workflow
    #: what the answer must rest on: a review that never opened one of these
    #: files has not read the change (review P1.3). Empty when the change
    #: touches no tracked path.
    changed_paths: tuple[str, ...] = ()


class ReviewWorkspacePort(Protocol):
    """Creates and destroys the isolated tree `review` reads."""

    def prepare(
        self, cwd: Path, base: str, *, cancelled: threading.Event | None = None
    ) -> ReviewWorkspace: ...

    def cleanup(self, workspace: ReviewWorkspace) -> None: ...


@dataclass(frozen=True, slots=True)
class ProcessOutcome:
    """What running an external command ended as.

    `end` is the port's own vocabulary, not an `int`: "the child exited 0" and
    "we killed it at its deadline" are different facts, and a caller that has
    only a returncode cannot tell them apart. `stdout`/`stderr` are here
    because `handoff` runs an AGENT: its report is the result, and a run that
    printed a diff and said "done" is not the same as one that printed nothing.
    """

    #: The child's exit status, or -1 when it never ran.
    returncode: int
    #: `True` when the executable could not be started at all.
    missing: bool = False
    stdout: str = ""
    stderr: str = ""
    #: `"exited"`, `"timed_out"`, `"cancelled"`, `"capped"` or `"pipe_held"`.
    end: str = "exited"

    @property
    def succeeded(self) -> bool:
        """The process ran to its own end with status 0."""
        return not self.missing and self.end == "exited" and self.returncode == 0

    @property
    def truncated(self) -> bool:
        """The BYTE CAP was hit, so the text is a prefix.

        One meaning: a caller reporting "the output hit its limit" cannot act on
        a held pipe, which is a different failure with a different remedy. Use
        `partial` to ask the broader question.
        """
        return self.end == "capped"

    @property
    def partial(self) -> bool:
        """The captured text is a prefix of what the child printed, for any reason."""
        return self.end in ("capped", "pipe_held")


class ProcessRunner(Protocol):
    """Runs one external command, with a deadline and no orphaned children.

    `handoff` needs this for two reasons the review named: a hung `codex` or
    `claude` must not wait forever, and a cancelled workflow must take its
    child process tree with it.
    """

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float | None = None,
        cancelled: threading.Event | None = None,
    ) -> ProcessOutcome:
        """Run `argv` to completion, under a deadline and a cancel flag.

        `cancelled` is not decoration: a handoff runs `codex exec` for up to
        two hours, and a cancelled request must stop the child rather than wait
        it out. A runner that ignores the flag is a runner that outlives the
        caller.
        """
        ...


class AuthTokenStore(Protocol):
    """The durable MCP token: read it, or write one atomically."""

    def read(self) -> str | None: ...

    def write(self, token: str) -> None: ...

    def exists(self) -> bool: ...
