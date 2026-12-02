"""The outside world of `chatgpt-use upgrade`: the package index, the
filesystem and the installer commands.

Everything the use case needs is reached through the methods below, so the
whole command can be exercised offline: the index lookup, the installer and the
skill discovery take their inputs as arguments and their outside effects as
callables.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from importlib import metadata
from pathlib import Path

from packaging.version import InvalidVersion, Version

from ..domain.skills import SkillInstall

__all__ = [
    "PACKAGE_NAME",
    "SystemUpgrade",
    "find_skill_installs",
    "installed_path",
    "plugin_installs",
    "route_for",
]

#: The name the command is published under. The index, the uv tool and the
#: pipx venv all know it by this name.
PACKAGE_NAME = "chatgpt-use"

#: The index the latest version is read from.
INDEX_URL = "https://pypi.org/pypi/{name}/json"

#: How long the index lookup may take. An explicit `upgrade` can wait a little.
FETCH_TIMEOUT_SECS = 10

#: Where the skill lives inside the installed package.
SKILL_RESOURCE = ("skill", "SKILL.md")

#: The project page, when the installed package does not name one.
DEFAULT_HOMEPAGE = "https://github.com/gazon1/chatgpt-use"


def _uv_cache(paths: list[Path]) -> bool:
    """Whether a path lives in the uv cache, where an ephemeral run lives.

    The cache directory names an archive or an environment, but only a `uv`
    directory above it makes it the uv cache and not some other project.
    """
    for path in paths:
        parts = [part.lower() for part in path.parts]
        for index, part in enumerate(parts):
            if (part.startswith("archive-") or part.startswith("environments")) and (
                "uv" in parts[:index]
            ):
                return True
    return False


def installed_path() -> Path | None:
    """Where the running package is installed (its site-packages), if it is.

    `importlib.metadata` answers this for every installer: the distribution
    lives where the installer put it.
    """
    try:
        distribution = metadata.distribution(PACKAGE_NAME)
    except metadata.PackageNotFoundError:
        return None
    return Path(str(distribution.locate_file("")))


def _route_of(paths: list[Path], installed: bool) -> str:
    """The route the given paths show.

    `installed` marks the path of the installed package: a plain
    `site-packages` there is a system-wide install, not a checkout.
    """
    parts = [part.lower() for path in paths for part in path.parts]
    texts = [str(path).replace("\\", "/").lower() for path in paths]
    if any(part == "pipx" for part in parts) and any(part == "venvs" for part in parts):
        return "pipx"
    if any("uv/tools/" in text and f"/{PACKAGE_NAME}/" in text for text in texts):
        return "uv-tool"
    if _uv_cache(paths) or "uvx" in parts:
        return "uvx"
    if any(part == ".venv" for part in parts):
        return "source"
    if not installed and any("site-packages" in text for text in texts):
        return "source"
    return "unknown"


def route_for(
    executable: Path, interpreter: Path | None = None, installed: Path | None = None
) -> str:
    """How the running command was installed.

    `uv-tool`, `pipx`, `uvx` (ephemeral), `source` (a checkout) or `unknown`.

    The install path of the package comes first: it is what the installer
    wrote. The executable and the interpreter are the fallback for a run where
    the distribution cannot be found — uv copies the executable into the tool
    bin directory on Windows, so only the venv still shows which tool env it
    is.
    """
    if installed is not None:
        route = _route_of([installed], installed=True)
        if route != "unknown":
            return route
    return _route_of([path for path in (executable, interpreter) if path is not None], False)


def plugin_installs(home: Path) -> list[SkillInstall]:
    """Plugin installs from `~/.claude/plugins/installed_plugins.json`."""
    registry = home / ".claude" / "plugins" / "installed_plugins.json"
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        plugins = data if isinstance(data, dict) else {}
    prefix = f"{PACKAGE_NAME}@"
    found: list[SkillInstall] = []
    for key, entries in plugins.items():
        if not str(key).startswith(prefix):
            continue
        entry = entries[0] if isinstance(entries, list) and entries else entries
        path = entry.get("installPath") if isinstance(entry, dict) else None
        found.append(
            SkillInstall(
                channel="claude-plugin",
                path=str(path or registry),
                update=f"claude plugin update {key}",
            )
        )
    return found


def _git_env() -> dict[str, str]:
    """The environment a `git` child gets: the caller's, without any `GIT_*`.

    A caller running inside a git hook (or any script that exported them) has
    `GIT_DIR` pointing at *its* repository. `git -C` then takes the directory
    asked about as the work tree of that repository: an unversioned folder
    reads as a clone of the caller's repo, and a pull writes to a checkout the
    user never named. Every `git` this project starts goes through here.
    """
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git_toplevel(directory: Path) -> Path | None:
    """The root of the git work tree containing `directory`, if any.

    The inherited `GIT_*` environment is dropped on purpose (see `_git_env`).
    """
    env = _git_env()
    try:
        done = subprocess.run(  # noqa: S603 - the git binary, no user input
            ("git", "-C", str(directory), "rev-parse", "--show-toplevel"),  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    top = done.stdout.strip()
    if not top:
        return None
    try:
        return Path(top).resolve()
    except OSError:
        return None


def find_skill_installs(home: Path) -> list[SkillInstall]:
    """Every installed copy of the skill.

    The Claude Code plugin, plus `~/.agents/skills`, `~/.claude/skills` and
    `~/.codex/skills` entries that are a git clone (the folder IS the clone's
    root) or a copied folder with a SKILL.md.
    """
    found = plugin_installs(home)
    seen: list[Path] = []
    for root in (".agents", ".claude", ".codex"):
        candidate = home / root / "skills" / PACKAGE_NAME
        try:
            real = candidate.resolve(strict=True)
        except OSError:
            continue
        if not real.is_dir() or real in seen:
            continue
        seen.append(real)
        if _git_toplevel(real) == real:
            found.append(
                SkillInstall(
                    channel="git",
                    path=str(real),
                    update=f"git -C {real} pull --ff-only",
                )
            )
        elif (real / "SKILL.md").is_file():
            found.append(
                SkillInstall(
                    channel="copy",
                    path=str(real),
                    update=f"npx skills update {PACKAGE_NAME}",
                )
            )
    return found


def packaged_skill() -> Path | None:
    """The SKILL.md the installed package carries, if it has one."""
    try:
        resource = metadata.files(PACKAGE_NAME)
    except metadata.PackageNotFoundError:
        return None
    if resource is None:
        return None
    for path in resource:
        parts = tuple(path.parts)
        if parts[-2:] == SKILL_RESOURCE:
            located = Path(str(metadata.distribution(PACKAGE_NAME).locate_file(str(path))))
            return located if located.is_file() else None
    return None


def _index_version(body: object, url: str) -> str:
    """The version the index names, checked against PEP 440."""
    info = body.get("info") if isinstance(body, dict) else None
    version = info.get("version") if isinstance(info, dict) else None
    if not isinstance(version, str) or not version:
        raise RuntimeError(f"{url} does not name a version")
    try:
        Version(version)
    except InvalidVersion as exc:
        raise RuntimeError(
            f"{url} names a version that is not a PEP 440 version: {version}"
        ) from exc
    return version


class SystemUpgrade:
    """The real ports: the index, the filesystem and the installer."""

    def __init__(
        self,
        home: Path | None = None,
        executable: Path | None = None,
        interpreter: Path | None = None,
        installed: Path | None = None,
        runner=subprocess.run,
        index_url: str = INDEX_URL,
    ) -> None:
        self.home = home if home is not None else Path.home()
        self.executable = executable if executable is not None else self._executable()
        self.interpreter = interpreter if interpreter is not None else Path(sys.executable)
        self.installed = installed if installed is not None else installed_path()
        self.runner = runner
        self.index_url = index_url

    @staticmethod
    def _executable() -> Path:
        """The script that is running, resolved through PATH."""
        found = shutil.which(PACKAGE_NAME)
        if found:
            return Path(found).resolve()
        return Path(sys.argv[0]).resolve()

    # -- the ports ----------------------------------------------------------

    def current_version(self) -> str:
        try:
            return metadata.version(PACKAGE_NAME)
        except metadata.PackageNotFoundError:
            from .. import __version__

            return __version__

    def latest_version(self) -> str:
        url = self.index_url.format(name=PACKAGE_NAME)
        request = urllib.request.Request(  # noqa: S310 - a fixed https index url
            url, headers={"User-Agent": PACKAGE_NAME}
        )
        try:
            with urllib.request.urlopen(  # noqa: S310 - a fixed https index url
                request, timeout=FETCH_TIMEOUT_SECS
            ) as response:
                body = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            raise RuntimeError(f"could not read {url}: {exc}") from exc
        return _index_version(body, url)

    def skill_installs(self) -> list[SkillInstall]:
        return find_skill_installs(self.home)

    def release_notes_url(self, latest: str) -> str:
        homepage = self.homepage()
        return f"{homepage}/releases/tag/v{latest}"

    def homepage(self) -> str:
        """The project page, from the metadata of the installed package."""
        try:
            meta = metadata.metadata(PACKAGE_NAME)
        except metadata.PackageNotFoundError:
            return DEFAULT_HOMEPAGE
        page = meta.get("Home-page") or meta.get("Homepage")
        if page:
            return page
        for entry in meta.get_all("Project-URL") or []:
            label, _, url = entry.partition(",")
            if label.strip().lower() in {"homepage", "home-page"}:
                return url.strip()
        return DEFAULT_HOMEPAGE

    def install(self, latest: str) -> tuple[bool, str]:
        """Install `latest` through the route this command was installed with."""
        route = route_for(self.executable, self.interpreter, self.installed)
        if route == "uv-tool":
            return self._run(
                ("uv", "tool", "upgrade", PACKAGE_NAME),
                f"uv tool upgrade {PACKAGE_NAME}",
            )
        if route == "pipx":
            return self._run(("pipx", "upgrade", PACKAGE_NAME), f"pipx upgrade {PACKAGE_NAME}")
        if route == "uvx":
            return True, f"ephemeral install: nothing to upgrade; run `uvx {PACKAGE_NAME}@{latest}`"
        if route == "source":
            return False, (
                "source checkout: update it with `git pull` and reinstall, "
                "or install the published release with "
                f"`uv tool install {PACKAGE_NAME}@{latest}`"
            )
        return False, (
            f"unknown install route: install the published release with "
            f"`uv tool install {PACKAGE_NAME}@{latest}`"
        )

    def refresh(self, skill: SkillInstall) -> tuple[bool, str]:
        """Refresh one installed copy of the skill."""
        label = f"skill [{skill.channel}] {skill.path}:"
        if skill.channel == "claude-plugin":
            key = skill.update.removeprefix("claude plugin update ")
            return self._run(
                ("claude", "plugin", "update", key),
                f"{label} `claude plugin update {key}`",
            )
        if skill.channel == "git":
            return self._refresh_git(skill, label)
        return self._refresh_copy(skill, label)

    # -- the outside effects ------------------------------------------------

    def _refresh_git(self, skill: SkillInstall, label: str) -> tuple[bool, str]:
        """Pull the clone the skill path names — and only that clone.

        The decision (issue #42): a refresh acts on the repository the skill
        path *is the top level of*. A path that is not the top level of its own
        repository is refused: pulling it would move a checkout the user never
        asked to touch. The `git` child also runs without the caller's
        `GIT_*`, so it can only ever act on the repository the path names.
        """
        path = Path(skill.path)
        top = _git_toplevel(path)
        if top is None:
            return False, f"{label} not refreshed: {skill.path} is not a git checkout"
        if top != path.resolve():
            return False, (
                f"{label} not refreshed: {skill.path} is inside the checkout at {top}, "
                "not its top level"
            )
        return self._run(
            ("git", "-C", skill.path, "pull", "--ff-only"),
            f"{label} `git pull --ff-only`",
            env=_git_env(),
        )

    def _refresh_copy(self, skill: SkillInstall, label: str) -> tuple[bool, str]:
        """Write the packaged skill over a copied one."""
        source = packaged_skill()
        if source is None:
            return False, f"{label} not refreshed: the installed package carries no SKILL.md"
        try:
            shutil.copyfile(source, Path(skill.path) / "SKILL.md")
        except OSError as exc:
            return False, f"{label} not updated ({exc})"
        return True, f"{label} updated"

    def _run(
        self, command: tuple[str, ...], label: str, env: dict[str, str] | None = None
    ) -> tuple[bool, str]:
        try:
            done = self.runner(command, capture_output=True, text=True, check=False, env=env)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"{label} failed: {exc}"
        if done.returncode == 0:
            return True, f"{label} done"
        detail = (done.stderr or "").strip()
        return False, f"{label} failed: {detail or f'exit {done.returncode}'}"
