"""The `grep` tool, on ripgrep.

The walk, the regex engine and the decoding are ripgrep's. That is the point:
the hand-written version used Python's `re`, which has no bound on a
pathological pattern, and its budget logic had to re-implement what a search
tool already does well.

What this module owns is the part ripgrep cannot decide for us:

- **Parity flags.** ripgrep by default respects `.gitignore`, skips hidden paths
  and skips binary files. The Rust reference (`src/tools.rs` → `tool_grep`) does
  none of those, so `--no-ignore --hidden --text` restore its behaviour. A port
  that silently stopped searching `.venv` or `build/` would be a different tool.
- **A global match cap.** `-m` is per-file, so it cannot express "stop after
  1000 matches in total". The JSON stream is consumed and cut at the cap, which
  also stops reading the output rather than filtering a finished result.
- **The contract's line shape**, `path:line: text`, and the partial footer.

`--json` is used instead of the default text output because the text format
would have to be parsed back apart — and a path may contain a colon.

Ripgrep is a REQUIREMENT, not an optimisation. The Python walk that used to
stand in for it searched by PATH: it checked a name, then opened it, and a
symlink swapped in between the two was followed. A search tool must not have
that shape, so the fallback is gone and `grep` says what is missing when
ripgrep is not installed.
"""

from __future__ import annotations

import contextvars
import json
import os
import threading
from pathlib import Path
from typing import Any

from ..process.output import End, run_bounded
from . import filesystem
from .search_base import GREP_MAX_LINE_CHARS, GREP_MAX_MATCHES, GrepResult
from .traversal import Traversal

__all__ = [
    "GREP_MAX_LINE_CHARS",
    "GREP_MAX_MATCHES",
    "GREP_TIMEOUT",
    "RG_ENV",
    "GrepResult",
    "grep",
    "rg_available",
]

#: How long one search may run. This is the bound Python's `re` could not give.
GREP_TIMEOUT = 30.0
#: How much of ripgrep's JSON stream is read. `--json` is verbose — a path
#: object per event — so this is generous, and it is a memory bound, not a
#: match bound: `GREP_MAX_MATCHES` decides how many lines the answer carries.
RG_OUTPUT_CAP = 8_000_000

#: Names a non-default `rg`, for a machine where it is not on `PATH`.
RG_ENV = "CHATGPT_USE_RG"

#: The flags that make ripgrep behave like the reference implementation.
#:
#: `--no-ignore --hidden` because the reference walks everything (`WalkDir`
#: with no filters); `--text` so a file with a NUL byte is still searched, as
#: `read_to_string` would have searched it; `--no-messages` so a permission
#: error on one file does not become output.
_PARITY_FLAGS = ("--no-ignore", "--hidden", "--text", "--no-messages")


def rg_available() -> str | None:
    """The ripgrep executable, or `None` when it is not installed."""
    configured = os.environ.get(RG_ENV)
    if configured:
        return configured if Path(configured).is_file() else None
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        if not directory:
            continue
        candidate = Path(directory) / "rg"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def grep(
    pattern: str,
    search: Path,
    workspace: Path,
    *,
    cancelled: threading.Event | None = None,
) -> GrepResult:
    """Search `search` for `pattern`, confined to `workspace`, within budget.

    `cancelled` is the caller's flag. A cancelled workflow must stop the
    search it started: a `grep` over a large tree otherwise keeps a core busy
    for its whole 30-second budget after nobody is waiting for the answer.
    """
    rg = rg_available()
    if rg is None:
        raise ValueError(
            "grep: ripgrep is required and was not found. Install it "
            "(https://github.com/BurntSushi/ripgrep#installing) or point "
            f"{RG_ENV} at the executable."
        )
    return _grep_with_rg(rg, pattern, search, workspace, cancelled=cancelled)


def _grep_with_rg(
    rg: str,
    pattern: str,
    search: Path,
    workspace: Path,
    *,
    cancelled: threading.Event | None = None,
) -> GrepResult:
    # The search root is opened ONCE, verified, and handed to ripgrep as a
    # descriptor (review R15). Passing `str(search)` made the tool re-walk every
    # component, so an ancestor swapped for a symlink after `resolve_path` moved
    # the search outside the workspace — the tool's own no-symlink default never
    # covered a replaced ANCESTOR. A descriptor cannot be re-pointed.
    try:
        if search.is_dir():
            root_fd = filesystem.open_beneath(search)
            root_path = search
        else:
            # A single FILE is searched in place: its parent is the verified
            # directory, and the file itself is named relative to that.
            root_fd = filesystem.open_beneath(search.parent)
            root_path = search.parent
    except OSError as exc:
        raise ValueError(f"grep: cannot open {search.name}: {exc.strerror or exc}") from None
    anchor = f"/proc/self/fd/{root_fd}"
    if root_path is not search:
        anchor = f"{anchor}/{search.name}"
    argv = [rg, *_PARITY_FLAGS, "--json", "-n", "--", pattern, anchor]
    # Recorded for the render: ripgrep echoes this anchor in every path it
    # prints, and the contract's shape is a workspace-relative one.
    _ANCHOR.set((root_fd, str(root_path)))
    try:
        # Bounded at the pipe: a search over a large tree produces far more JSON
        # than the answer needs, and `subprocess.run` would hold all of it in
        # memory before the match cap was ever consulted.
        run = run_bounded(
            argv,
            timeout=GREP_TIMEOUT,
            cancelled=cancelled,
            cap=RG_OUTPUT_CAP,
            pass_fds=[root_fd],
        )
    except OSError as exc:
        raise ValueError(f"grep: could not run ripgrep: {exc}") from None
    finally:
        os.close(root_fd)
    if cancelled is not None and cancelled.is_set():
        return GrepResult(matches=[], traversal=Traversal.partial("the search was cancelled"))
    if run.stopped and not run.stdout:
        return GrepResult(
            matches=[],
            traversal=Traversal.partial(f"the search ran out of its {GREP_TIMEOUT:g}s budget"),
        )

    # `rg`'s own contract: 0 means matches were found, 1 means none were, and
    # ANYTHING ELSE is an error (2 is "some file could not be searched", 64 is
    # a usage error, 70 an internal one).
    #
    # The earlier version treated exit 2 as a success whenever output was
    # present, on the theory that "it printed the matches it got to". That is
    # the bug the review names: `rg` exited 2 precisely because part of the
    # tree could not be read, so those matches are a PARTIAL answer being
    # reported as a complete one. "No matches in what I could read" is not
    # "no matches", and a caller that reads it that way concludes the codebase
    # does not contain the thing it was looking for.
    error_note: str | None = None
    if run.returncode not in (0, 1):
        detail = run.stderr.strip()
        if "regex parse error" in detail or "regex error" in detail:
            # The reference's wording for a bad pattern, so a caller that
            # matched on it keeps working.
            raise ValueError(f"grep: invalid regex {pattern!r}: {detail}")
        if not run.stdout.strip():
            raise ValueError(f"grep: ripgrep failed: {detail or f'exit {run.returncode}'}")
        # Matches exist, but the search did not finish. Report them as partial
        # rather than as an error: the lines found are real, and losing them
        # would be worse than reporting them honestly.
        error_note = f"ripgrep exited {run.returncode} and the search is incomplete"
        if detail:
            error_note += f": {detail.splitlines()[0]}"

    matches: list[str] = []
    stopped: str | None = error_note
    for line in run.stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") != "match":
            continue
        if len(matches) >= GREP_MAX_MATCHES:
            stopped = f"stopped at {GREP_MAX_MATCHES} matches"
            break
        rendered = _render(event, workspace)
        if rendered is not None:
            matches.append(rendered)
    if stopped is None and (run.partial or run.stopped):
        # The output cut the JSON before the match cap did: the answer is a
        # prefix, and saying so is the difference between "no more matches" and
        # "I stopped looking". WHICH limit depends on the cause, and the cause
        # is `run.end` — not a boolean (review R12).
        #
        # `run.stopped` is every non-exited outcome, so a branch on "not
        # `truncated`" blamed a held pipe for a TIMEOUT: a deadline that fired
        # as the process exited leaves status 0/1 with output present, no cap,
        # and a message telling the model a descendant had taken the pipe.
        if run.truncated:
            stopped = f"the search output reached its {RG_OUTPUT_CAP} character budget"
        elif run.end is End.timed_out:
            stopped = f"the search ran out of its {GREP_TIMEOUT:g}s budget"
        elif run.end is End.pipe_held:
            stopped = "the search output was cut short: a process it started kept the pipe open"
        else:
            # `End.cancelled` with output already captured, or a stop this
            # module does not have a better sentence for. Name the outcome
            # rather than guess at a cause.
            stopped = f"the search was stopped early ({run.end.value})"
    traversal = Traversal.partial(stopped) if stopped else Traversal.complete()
    return GrepResult(matches=matches, traversal=traversal)


#: The descriptor ripgrep was given as its root, for the current call, and the
#: REAL root it stands for. A `ContextVar`, not a module global: two concurrent
#: searches must not read each other's anchor, and the render happens on the
#: same thread as the call.
_ANCHOR: contextvars.ContextVar[tuple[int, str]] = contextvars.ContextVar(
    "anchor", default=(-1, "")
)


def _unanchor(path: str) -> str:
    """Replace the descriptor anchor ripgrep echoed with the real search root.

    Ripgrep prints the root it was GIVEN, which is `/proc/self/fd/N` now that
    the search is anchored to a verified descriptor (review R15). The contract's
    shape is a workspace-relative path, so the anchor is swapped back first.
    """
    fd, root = _ANCHOR.get()
    if fd < 0:
        return path
    prefix = f"/proc/self/fd/{fd}"
    if path == prefix:
        return root
    if path.startswith(prefix + "/"):
        return root + path[len(prefix) :]
    return path


def _render(event: dict[str, Any], workspace: Path) -> str | None:
    """One match in the contract's shape: `path:line: text`."""
    data = event.get("data") or {}
    path = _text_of(data.get("path"))
    line_no = data.get("line_number")
    body = _text_of(data.get("lines"))
    if path is None or line_no is None or body is None:
        return None
    # Ripgrep echoes the root it was given, which is `/proc/self/fd/N` now that
    # the search is anchored to a verified descriptor (review R15). The contract
    # shape is a WORKSPACE-relative path, so the anchor is replaced by the real
    # root before `_relative` sees it.
    display = _relative(Path(_unanchor(path)), workspace)
    # `--text` searches a binary file as bytes; a NUL has no line to show, so
    # it is replaced rather than written into the reply.
    text = body.replace("\x00", " ").rstrip("\n")
    if len(text) > GREP_MAX_LINE_CHARS:
        text = text[:GREP_MAX_LINE_CHARS] + "…[line truncated]"
    return f"{display}:{line_no}: {text}"


def _text_of(value: Any) -> str | None:
    """The `text` member of a ripgrep path/lines object, if it has one."""
    if isinstance(value, dict):
        text = value.get("text")
        return text if isinstance(text, str) else None
    return None


def _relative(path: Path, workspace: Path) -> str:
    """The path as the reference prints it: relative to the workspace."""
    try:
        return path.resolve().relative_to(workspace.resolve()).as_posix()
    except (ValueError, OSError):
        try:
            return path.relative_to(workspace).as_posix()
        except ValueError:
            return path.as_posix()
