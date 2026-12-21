"""Print the CHANGELOG section for a release tag, after checking the tag matches the package.

The release workflow runs this on a pushed tag such as ``v0.2.0``. It exits non-zero, and nothing
is published, when the version is not plain X.Y.Z (pre-releases are not published), when the tag is
not ``v`` plus the version in pyproject.toml, when CHANGELOG.md has no
dated section for that version, or when the section is empty. Otherwise it prints the section body,
which becomes the GitHub release notes. With GITHUB_REPOSITORY set (Actions sets it), relative links
are rewritten to the files at that tag, because a release page resolves no relative link.

    python script/release-notes.py v0.2.0
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HEADING = re.compile(
    r"^## \[(?P<version>[^\]]+)\](?: - (?P<date>\d{4}-\d{2}-\d{2}))?\s*$"
)


class ReleaseError(Exception):
    pass


def package_version(pyproject: Path) -> str:
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]


def section(changelog: str, version: str) -> str:
    """The body under ``## [version] - date``, up to the next ``## `` heading or link list."""
    body: list[str] | None = None
    for line in changelog.splitlines():
        heading = HEADING.match(line)
        if body is not None and (heading or line.startswith("## ")):
            break
        if heading and heading.group("version") == version:
            if not heading.group("date"):
                raise ReleaseError(
                    f"CHANGELOG.md has [{version}] without a release date"
                )
            body = []
            continue
        if body is not None:
            body.append(line)
    if body is None:
        raise ReleaseError(f"CHANGELOG.md has no section for {version}")
    text = "\n".join(body).strip()
    # Reference-style link definitions at the end of the file belong to no single release.
    text = re.sub(r"(?m)^\[[^\]]+\]: \S+\s*$", "", text).strip()
    if not text:
        raise ReleaseError(f"the CHANGELOG.md section for {version} is empty")
    return text


def absolute_links(text: str, repository: str, tag: str) -> str:
    def rewrite(match: re.Match[str]) -> str:
        target = match.group(2)
        if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
            return match.group(0)
        return f"{match.group(1)}(https://github.com/{repository}/blob/{tag}/{target})"

    return re.sub(r"(\[[^\]]*\])\(([^)\s]+)\)", rewrite, text)


def release_notes(tag: str, root: Path = ROOT, repository: str | None = None) -> str:
    version = package_version(root / "pyproject.toml")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ReleaseError(
            f"version {version} is not X.Y.Z; pre-releases are not published"
        )
    if tag != f"v{version}":
        raise ReleaseError(f"tag {tag} does not match the package version {version}")
    notes = section((root / "CHANGELOG.md").read_text(encoding="utf-8"), version)
    return absolute_links(notes, repository, tag) if repository else notes


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: release-notes.py vX.Y.Z", file=sys.stderr)
        return 2
    try:
        print(release_notes(argv[1], repository=os.environ.get("GITHUB_REPOSITORY")))
    except ReleaseError as error:
        print(f"release refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
