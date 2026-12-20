"""Every relative link in the tracked Markdown pages points at a file that exists.

The README links into docs/ and docs pages link to each other and to source files. A page that is
renamed or removed leaves a dead link that no other test notices, and a reader following the docs
hits it first.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def tracked() -> set[Path]:
    """Tracked files and their folders: a link to an ignored local file is dead on a fresh clone."""
    listed = subprocess.run(
        ["git", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    files = {ROOT / name for name in listed}
    return files | {folder for path in files for folder in path.parents}


def tracked_markdown() -> list[Path]:
    return sorted(path for path in tracked() if path.suffix == ".md")


def dead_links(page: Path, known: set[Path]) -> list[str]:
    dead = []
    for target in LINK.findall(page.read_text(encoding="utf-8")):
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        path = target.split("#", 1)[0]
        if (page.parent / path).resolve() not in known:
            dead.append(target)
    return dead


def test_tracked_markdown_includes_the_readme_and_docs():
    pages = {page.relative_to(ROOT).as_posix() for page in tracked_markdown()}
    assert "README.md" in pages
    assert "docs/how-it-works.md" in pages


def test_no_relative_link_is_dead():
    known = tracked()
    found = {
        page.relative_to(ROOT).as_posix(): dead_links(page, known)
        for page in tracked_markdown()
    }
    assert {page: links for page, links in found.items() if links} == {}


def test_a_dead_link_is_reported(tmp_path):
    page = tmp_path / "page.md"
    (tmp_path / "there.md").write_text("x")
    page.write_text(
        "[ok](there.md) [gone](missing.md#part) [web](https://example.com) [here](#top)"
    )
    (tmp_path / "ignored.md").write_text("on disk, not tracked")
    page.write_text(page.read_text() + " [local](ignored.md)")
    known = {tmp_path, tmp_path / "there.md"}
    assert dead_links(page, known) == ["missing.md#part", "ignored.md"]
