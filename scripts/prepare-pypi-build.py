#!/usr/bin/env python3
"""Point the published metadata at the distribution PyPI serves.

`chatgpt-use` depends on the shared process library (`gazon1/pgroups`, ADR
0011). In the tree that is developed and tested, that dependency is the
IMMUTABLE wheel of the library's release, pinned by URL and by SHA256: the
tests run against exactly the artifact the pin names, and `uv.lock` records
its hash.

An index cannot serve that pin. Warehouse refuses an uploaded artifact whose
own metadata declares a direct dependency
(`warehouse/forklift/legacy.py`, `_validate_artifact_dependencies`), so the
published metadata has to name the distribution the index serves:
`gazon-process-kit==0.3.0` (ADR 0012).

So this script rewrites the ONE requirement, in the file it is given, and the
release workflow runs it before the build. The checkout a release runs in is
disposable, so the rewrite happens there and nowhere else - a developer's
tree keeps the pinned artifact, and the tests keep running against it.

The script also checks the artifact that is about to be uploaded, so a build
that still carries the direct reference fails the release here, with a
message that says what is wrong, instead of failing at the index with a 400.

Usage:

    prepare-pypi-build.py [PYPROJECT]            rewrite the requirement
    prepare-pypi-build.py --check-wheel WHEEL    check the metadata of a wheel
"""

from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path

#: The distribution the index serves. The IMPORT name of the library is
#: `process_kit` and does not change (ADR 0010); this is the name the
#: distribution is published under (ADR 0012).
DISTRIBUTION = "gazon-process-kit"
#: The name of the PINNED artifact's own distribution: the wheel that is
#: downloaded and hashed is the wheel of `process-kit`.
PINNED_NAME = "process-kit"
#: The version, exact: a range would make the behaviour of an installation a
#: function of the day it was installed.
VERSION = "0.3.0"
#: The requirement the published metadata carries.
PUBLISHED_REQUIREMENT = f"{DISTRIBUTION}=={VERSION}"

#: The pinned direct reference in the development tree: the requirement that
#: names the artifact, by URL and by hash.
DIRECT_REFERENCE = re.compile(
    r'"(?P<name>[A-Za-z0-9._-]+) @ (?P<url>[^"#]+)(?:#sha256=(?P<hash>[0-9a-f]{64}))?"'
)

#: The file name of a wheel says which distribution and which version it is.
WHEEL_NAME = re.compile(r"^(?P<name>[A-Za-z0-9_.]+)-(?P<version>[0-9][A-Za-z0-9.]*?)(-\d[^-]*)?-")

#: The name of a requirement, as an index compares names.
REQUIREMENT_NAME = re.compile(r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)")


def normalize(name: str) -> str:
    """The name of a distribution, the way an index compares names.

    `process_kit`, `process-kit` and `Process.Kit` are one distribution:
    the name is compared with the runs of `-`, `_` and `.` folded into one
    `-` and the case folded away.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_name(requirement: str) -> str:
    """The distribution a requirement names."""
    found = REQUIREMENT_NAME.match(requirement)
    return normalize(found.group("name")) if found else ""


def requirement_version(requirement: str) -> str:
    """The version a requirement pins, or an empty string.

    Only an EXACT pin counts: a range is a different promise, and the
    published metadata promises one version.
    """
    base = requirement.split(";", 1)[0].strip()
    if "==" not in base:
        return ""
    return base.split("==", 1)[1].strip()


def rewrite(text: str) -> str:
    """Return `text` with the pinned reference replaced by the published one.

    The rewrite is idempotent: a file that already names the distribution is
    returned unchanged, so the script can run twice on the same checkout.
    """
    found = DIRECT_REFERENCE.findall(text)
    if not found:
        if PUBLISHED_REQUIREMENT in text:
            return text
        raise SystemExit(
            "error: no requirement on the shared library was found; "
            "the dependency moved and this script must follow it"
        )
    if len(found) > 1:
        raise SystemExit(
            f"error: {len(found)} requirements on the shared library were found; "
            "the script rewrites exactly one"
        )
    check_pin(text)
    return DIRECT_REFERENCE.sub(f'"{PUBLISHED_REQUIREMENT}"', text)


def check_pin(text: str) -> None:
    """The pinned artifact must be the one the requirement names.

    A direct reference names a distribution AND an artifact: the file name
    of the wheel says which distribution and which version that artifact
    is. So the two have to agree - a pin that names one distribution and
    points at the wheel of another installs something else, and the hash
    would not save it.
    """
    found = DIRECT_REFERENCE.findall(text)
    if len(found) != 1:
        raise SystemExit(
            f"error: {len(found)} pinned references on the shared library were found; "
            "there is exactly one"
        )
    name, url, digest = found[0]
    filename = url.rsplit("/", 1)[-1]
    match = WHEEL_NAME.match(filename)
    if match is None:
        raise SystemExit(
            f"error: the pinned artifact is not a wheel this script can read: {filename}"
        )
    if normalize(match.group("name")) != normalize(name):
        raise SystemExit(
            f"error: the requirement names {name}, and the pinned artifact is {filename}; "
            "the pin has to name the distribution the artifact belongs to"
        )
    if match.group("version") != VERSION:
        raise SystemExit(
            f"error: the pinned artifact is {filename}, and the published requirement is "
            f"{PUBLISHED_REQUIREMENT}; the versions have to be the same"
        )
    if not digest:
        raise SystemExit(
            f"error: the pinned artifact {filename} is not pinned by its hash; "
            "the artifact has to be the one the tree was tested against"
        )


def requirements_of(wheel: Path) -> list[str]:
    """The `Requires-Dist` entries of the METADATA of a built wheel."""
    with zipfile.ZipFile(wheel) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise SystemExit(f"error: {wheel} carries {len(names)} METADATA files, not one")
        metadata = archive.read(names[0]).decode("utf-8")
    return [
        line.split(":", 1)[1].strip()
        for line in metadata.splitlines()
        if line.startswith("Requires-Dist:")
    ]


def check_wheel(wheel: Path) -> None:
    """Refuse a wheel the index would refuse.

    The index serves a wheel only if its metadata declares no direct
    dependency, and the dependency on the shared library must be the one the
    index can serve - EXACTLY one requirement, under the published name,
    at the published version. A wheel that declares the library twice, or
    under another name, or at another version, installs something else than
    the tree was tested against.
    """
    requirements = requirements_of(wheel)
    direct = [item for item in requirements if " @ " in item]
    if direct:
        raise SystemExit(
            f"error: {wheel} declares a direct dependency: {direct[0]}; "
            "the index refuses to serve such an artifact"
        )
    shared = [
        item
        for item in requirements
        if requirement_name(item) in {normalize(DISTRIBUTION), normalize(PINNED_NAME)}
    ]
    if not shared:
        raise SystemExit(
            f"error: {wheel} does not require {PUBLISHED_REQUIREMENT}; "
            "the shared library is missing from the published metadata"
        )
    if len(shared) > 1:
        raise SystemExit(
            f"error: {wheel} requires the shared library {len(shared)} times: {shared}; "
            f"the published metadata requires it exactly once, as {PUBLISHED_REQUIREMENT}"
        )
    if (
        requirement_name(shared[0]) != normalize(DISTRIBUTION)
        or requirement_version(shared[0]) != VERSION
    ):
        raise SystemExit(
            f"error: {wheel} requires {shared[0]}; the published metadata requires exactly "
            f"{PUBLISHED_REQUIREMENT}"
        )


def main(argv: list[str]) -> int:
    if argv[:1] in (["-h"], ["--help"]):
        print(__doc__)
        return 0
    if len(argv) >= 2 and argv[0] == "--check-wheel":
        if len(argv) != 2:
            raise SystemExit("error: --check-wheel takes exactly one wheel")
        check_wheel(Path(argv[1]))
        print(f"{argv[1]} carries the published requirement {PUBLISHED_REQUIREMENT}")
        return 0
    path = Path(argv[0]) if argv else Path(__file__).resolve().parents[1] / "pyproject.toml"
    original = path.read_text(encoding="utf-8")
    rewritten = rewrite(original)
    if rewritten != original:
        path.write_text(rewritten, encoding="utf-8")
        print(f"{path} now requires {PUBLISHED_REQUIREMENT}")
    else:
        print(f"{path} already requires {PUBLISHED_REQUIREMENT}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
