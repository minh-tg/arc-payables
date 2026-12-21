"""The release workflow publishes only a tag that matches the package and a dated changelog entry."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "script" / "release-notes.py"


def _load():
    spec = importlib.util.spec_from_file_location("release_notes", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


notes = _load()

CHANGELOG = """# Changelog

## [Unreleased]

### Added

- Something not released yet.

## [0.3.0] - 2027-01-05

### Fixed

- A fix, see [the guide](docs/guide.md) and [the spec](https://example.com/spec).

## [0.2.0]

### Added

- Undated.

## [0.1.0] - 2026-10-18

The first one.

[0.3.0]: https://github.com/example/repo/releases/tag/v0.3.0
"""


@pytest.fixture
def project(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.3.0"\n'
    )
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    return tmp_path


def test_the_section_for_the_tag_is_returned_alone(project):
    text = notes.release_notes("v0.3.0", project)
    assert text.startswith("### Fixed")
    assert "A fix" in text
    assert "Unreleased" not in text and "Undated" not in text


def test_a_tag_that_differs_from_the_package_version_is_refused(project):
    with pytest.raises(notes.ReleaseError, match="does not match"):
        notes.release_notes("v0.3.1", project)
    with pytest.raises(notes.ReleaseError, match="does not match"):
        notes.release_notes("0.3.0", project)


def test_a_pre_release_version_is_refused(project):
    (project / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.3.0rc1"\n'
    )
    with pytest.raises(notes.ReleaseError, match="not X.Y.Z"):
        notes.release_notes("v0.3.0rc1", project)


def test_an_undated_section_is_refused(project):
    (project / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.2.0"\n'
    )
    with pytest.raises(notes.ReleaseError, match="without a release date"):
        notes.release_notes("v0.2.0", project)


def test_a_missing_section_is_refused(project):
    (project / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.4.0"\n'
    )
    with pytest.raises(notes.ReleaseError, match="no section"):
        notes.release_notes("v0.4.0", project)


def test_the_last_section_drops_link_definitions(project):
    (project / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0.1.0"\n'
    )
    assert notes.release_notes("v0.1.0", project) == "The first one."


def test_an_empty_section_is_refused():
    with pytest.raises(notes.ReleaseError, match="empty"):
        notes.section(
            "## [1.0.0] - 2027-01-01\n\n## [0.9.0] - 2026-01-01\n- old\n", "1.0.0"
        )


def test_relative_links_point_at_the_tagged_files(project):
    text = notes.release_notes("v0.3.0", project, repository="owner/repo")
    assert (
        "[the guide](https://github.com/owner/repo/blob/v0.3.0/docs/guide.md)" in text
    )
    assert "[the spec](https://example.com/spec)" in text


def test_the_command_exits_non_zero_on_a_refusal():
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "v999.0.0"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert "release refused" in run.stderr
    assert run.stdout == ""
