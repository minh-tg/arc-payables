"""The sandbox setup script stays on this machine, needs no prompts, and never echoes a secret."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "script" / "erpnext-sandbox-setup.sh"
BASH = shutil.which("bash")


# Basic utilities the script itself calls. Some systems (NixOS) keep none of them on the default
# search path, so they are linked into one directory instead of adding the real PATH, which would
# let the script reach a real podman or docker.
CORE_UTILITIES = (
    "awk",
    "cat",
    "chmod",
    "date",
    "dirname",
    "grep",
    "head",
    "mkdir",
    "mktemp",
    "rm",
    "sed",
    "seq",
    "sort",
    "tail",
    "tr",
)


def _system_path(scratch: Path) -> str:
    missing = [name for name in CORE_UTILITIES if not shutil.which(name, path=os.defpath)]
    if not missing:
        return os.defpath
    linked = scratch / "core-utilities"
    linked.mkdir(exist_ok=True)
    for name in missing:
        real = shutil.which(name)
        if real and not (linked / name).exists():
            (linked / name).symlink_to(real)
    return f"{os.defpath}:{linked}"


def run(args, path, include_system_path=True, **env):
    search = f"{path}:{_system_path(Path(path).parent)}" if include_system_path else str(path)
    return subprocess.run(
        [BASH, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env={"PATH": search, "HOME": env.pop("HOME", "/nonexistent-home"), **env},
    )


@pytest.fixture
def stub_tools(tmp_path):
    """Stand-ins for every program the real pass starts; each one records that it ran."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    marker = tmp_path / "invoked"
    tools = ("podman", "podman-compose", "docker", "python3", "uv", "bench", "curl")
    for name in tools:
        stub = bindir / name
        stub.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' {name} >> '{marker}'\nexit 0\n")
        stub.chmod(0o755)
    return bindir, marker


def test_the_script_parses():
    assert subprocess.run([BASH, "-n", str(SCRIPT)], capture_output=True).returncode == 0


def test_dry_run_prints_the_seven_steps_and_starts_nothing(stub_tools):
    bindir, marker = stub_tools
    result = run(["--dry-run"], bindir)
    assert result.returncode == 0, result.stderr
    numbered = dict(re.findall(r"(?m)^(\d)\. (.+)$", result.stdout))
    assert sorted(numbered) == [str(n) for n in range(1, 8)]
    assert "podman-compose" in numbered["1"]
    assert "docker-compose.yml" in numbered["2"]
    assert "new-site" in SCRIPT.read_text()
    assert not marker.exists(), marker.read_text()


def test_dry_run_is_the_default_plan_and_names_the_tool(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    result = run(["--dry-run"], empty, include_system_path=False)
    assert result.returncode == 0, result.stderr
    assert "1. Container tool:" in result.stdout
    assert "none found" in result.stdout


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
def test_a_remote_erpnext_url_is_refused_before_anything_runs(args, stub_tools):
    bindir, marker = stub_tools
    result = run(args, bindir, FRAPPE_URL="https://erp.example.com")
    assert result.returncode == 2
    assert "must be http://127.0.0.1 or http://localhost" in result.stderr
    assert not marker.exists(), marker.read_text()


def test_help_prints_the_flags_and_starts_nothing(stub_tools):
    bindir, marker = stub_tools
    result = run(["--help"], bindir)
    assert result.returncode == 0
    assert "--dry-run" in result.stdout and "--help" in result.stdout
    assert not marker.exists(), marker.read_text()


def test_an_unknown_argument_is_refused(stub_tools):
    bindir, _ = stub_tools
    result = run(["--apply"], bindir)
    assert result.returncode == 2
    assert "Unknown argument: --apply" in result.stderr


def test_no_echo_or_printf_line_prints_a_password_or_key():
    printed = [line for line in SCRIPT.read_text().splitlines() if line.lstrip().startswith(("echo", "printf"))]
    assert printed
    for line in printed:
        for name in re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", line):
            assert not name.upper().endswith(("PASSWORD", "SECRET", "KEY", "TOKEN")), line


def test_the_generated_secrets_only_reach_their_files():
    text = SCRIPT.read_text()
    # The Administrator password is generated once and passed as a bench argument from the file.
    assert "secrets.token_urlsafe" in text
    assert '--admin-password "$(cat "$ADMIN_PASSWORD_FILE")"' in text
    assert "chmod 600" in text
    # Keys are parsed out of the bench output inside python and written with mode 600.
    assert "os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600" in text
    assert "FRAPPE_API_SECRET=" in text
    assert "set -x" not in text


def test_the_pass_is_idempotent_and_never_forces_or_drops_anything():
    text = SCRIPT.read_text()
    assert text.count("already exists") >= 3
    assert "wizard skipped" in text and "Kept the existing API key pair" in text
    assert "--force" not in text
    assert "drop-site" not in text
    assert "down -v" not in text
    assert "rm -rf" in text and '"$TMPDIR_RUN"' in text
    # The wrapper for the Podman API socket is the proven one-line fallback.
    assert 'podman --remote --url "unix:///run/user/$(id -u)/podman/podman.sock"' in text
    assert "--podman-path" in text
    # The wizard call is the non-interactive one, not the browser flow.
    assert "frappe.desk.page.setup_wizard.setup_wizard.setup_complete" in text
    assert "--set-default" in text and "--install-app erpnext" in text


def test_the_credentials_file_lives_in_a_git_ignored_directory():
    ignored = subprocess.run(["git", "check-ignore", "-q", ".secret/erpnext-sandbox.env"], cwd=ROOT).returncode
    assert ignored == 0


def test_the_dry_run_leaves_the_repository_untouched(stub_tools):
    bindir, _ = stub_tools
    before = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    assert run(["--dry-run"], bindir).returncode == 0
    after = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
    assert before == after


COMPANY_RECORD = ("Company", "Arc Demo Inc")
USER_RECORD = ("User", "ap-agent@arc-demo.test")


def _run_on_an_existing_site(
    tmp_path, in_site, running, backup_works=True, settings=None, records=(), key="k", url=None
):
    """Runs a copy of the script, because it writes its private files next to itself."""
    copy = tmp_path / "copy"
    (copy / "script").mkdir(parents=True)
    (copy / "deploy" / "erpnext").mkdir(parents=True)
    env_file = copy / ".secret" / "erpnext-sandbox.env"
    if settings is not None:
        env_file.parent.mkdir()
        env_file.write_text(settings)
    script = shutil.copy(SCRIPT, copy / "script")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    calls = tmp_path / "calls"
    for name in ("podman", "rm", "uv"):
        (bindir / name).write_text(f"#!{BASH}\nexit 0\n")
    (bindir / "python3").write_text(f'#!{BASH}\nexec "{sys.executable}" "$@"\n')
    # Without records in ERPNext, the script stops in the setup wizard, right after the site step.
    known = "".join(f"""  *execute*'"doctype":"{doctype}"'*) echo '{name}' ;;\n""" for doctype, name in records)
    # The user in ERPNext has this access key.
    if key is not None:
        known = f"""  *execute*'"api_key"'*) echo '{{"api_key": {json.dumps(key or None)}}}' ;;\n{known}"""
    known += """  *generate_keys*) echo '{"api_key": "new-key", "api_secret": "new-secret"}' ;;\n"""
    (bindir / "podman-compose").write_text(
        f"""#!{BASH}
case "$*" in
  *"bench version") echo "erpnext {running}" ;;
  *list-apps) [ -z "{in_site}" ] || echo "erpnext {in_site} UNVERSIONED" ;;
  *" backup --backup-path "*/private/before-{running}-*) echo backup >> "{calls}"; exit {0 if backup_works else 1} ;;
  *" migrate") echo migrate >> "{calls}" ;;
{known}  *execute*) exit 1 ;;
esac
"""
    )
    for stub in bindir.iterdir():
        stub.chmod(0o755)
    result = subprocess.run(
        [BASH, str(script)],
        capture_output=True,
        text=True,
        timeout=30,
        env={"PATH": f"{bindir}:{_system_path(tmp_path)}", "HOME": str(tmp_path), "TMPDIR": str(tmp_path)}
        | ({"FRAPPE_URL": url} if url else {}),
    )
    return result, calls.read_text().split() if calls.exists() else [], env_file


@pytest.mark.parametrize(
    ("in_site", "running", "backup_works", "steps", "says"),
    [
        ("15.121.5", "15.129.2", True, ["backup", "migrate"], "Updating it to 15.129.2, after a backup"),
        ("15.121.5", "15.129.2", False, ["backup"], "The backup failed, so the site was not updated"),
        ("15.129.2", "15.129.2", True, [], "already exists; left untouched"),
        ("15.129.2", "15.121.5", True, [], "starts the older 15.121.5. Nothing was changed"),
        ("", "15.129.2", True, [], "Could not read the ERPNext version"),
    ],
)
def test_an_existing_site_is_updated_only_after_a_backup(tmp_path, in_site, running, backup_works, steps, says):
    result, done, _ = _run_on_an_existing_site(tmp_path, in_site, running, backup_works)
    assert says in result.stdout + result.stderr
    assert done == steps
    # Only a site that is up to date goes on to the next step.
    assert ("4. Setup wizard" in result.stdout) == ("left untouched" in says or "Updating" in says)


@pytest.mark.parametrize(("in_site", "steps"), [("15.121.5", ["backup", "migrate"]), ("15.129.2", [])])
def test_a_finished_sandbox_keeps_its_settings_and_is_not_set_up_again(tmp_path, in_site, steps):
    """The later steps refuse a demo bill that was paid, after they cleared the account settings."""
    settings = (
        "FRAPPE_URL=http://127.0.0.1:8080\nFRAPPE_API_KEY=k\nFRAPPE_API_SECRET=s\nFRAPPE_COMPANY='Arc Demo Inc'\n"
    )
    result, done, env_file = _run_on_an_existing_site(
        tmp_path, in_site, "15.129.2", settings=settings, records=[COMPANY_RECORD, USER_RECORD]
    )
    assert result.returncode == 0, result.stderr
    assert done == steps
    assert "already set up" in result.stdout and "4. Setup wizard" not in result.stdout
    assert env_file.read_text() == settings


FINISHED = "FRAPPE_URL={url}\nFRAPPE_API_KEY={key}\nFRAPPE_API_SECRET={secret}\nFRAPPE_COMPANY='Arc Demo Inc'\n"


@pytest.mark.parametrize("url", ["http://localhost:8080", "http://127.0.0.1:8080"])
def test_localhost_and_its_address_are_the_same_sandbox(tmp_path, url):
    settings = FINISHED.format(url="http://localhost:8080", key="k", secret="s")
    result, _, env_file = _run_on_an_existing_site(
        tmp_path, "15.129.2", "15.129.2", settings=settings, records=[COMPANY_RECORD, USER_RECORD], url=url
    )
    assert result.returncode == 0, result.stderr
    assert "already set up" in result.stdout and env_file.read_text() == settings


def test_another_port_is_another_sandbox(tmp_path):
    settings = FINISHED.format(url="http://localhost:8080", key="k", secret="s")
    result, _, _ = _run_on_an_existing_site(
        tmp_path,
        "15.129.2",
        "15.129.2",
        settings=settings,
        records=[COMPANY_RECORD, USER_RECORD],
        url="http://localhost:9090",
    )
    assert "already set up" not in result.stdout


def test_old_access_keys_are_replaced_and_the_account_settings_stay(tmp_path):
    url = "http://127.0.0.1:8080"
    result, _, env_file = _run_on_an_existing_site(
        tmp_path,
        "15.129.2",
        "15.129.2",
        settings=FINISHED.format(url=url, key="old", secret="old-secret"),
        records=[COMPANY_RECORD, USER_RECORD],
    )
    assert result.returncode == 0, result.stderr
    assert env_file.read_text() == FINISHED.format(url=url, key="new-key", secret="new-secret")
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert "new-key" not in result.stdout + result.stderr and "new-secret" not in result.stdout + result.stderr


def test_a_setup_that_stopped_before_the_keys_is_finished_despite_a_leftover_file(tmp_path):
    settings = FINISHED.format(url="http://127.0.0.1:8080", key="old", secret="old-secret")
    result, _, _ = _run_on_an_existing_site(
        tmp_path, "15.129.2", "15.129.2", settings=settings, records=[COMPANY_RECORD, USER_RECORD], key=""
    )
    assert "already set up" not in result.stdout and "6. ERPNext bootstrap" in result.stdout


def test_a_key_that_cannot_be_read_is_not_replaced(tmp_path):
    settings = FINISHED.format(url="http://127.0.0.1:8080", key="k", secret="s")
    result, _, env_file = _run_on_an_existing_site(
        tmp_path, "15.129.2", "15.129.2", settings=settings, records=[COMPANY_RECORD, USER_RECORD], key=None
    )
    assert result.returncode == 1
    assert "no key was changed" in result.stderr
    assert env_file.read_text() == settings


@pytest.mark.parametrize(("key", "kept"), [("k", True), ("", False), ("k2", False)])
def test_a_leftover_file_does_not_lend_its_keys_to_a_new_sandbox(tmp_path, key, kept):
    settings = "FRAPPE_URL=http://127.0.0.1:8080\nFRAPPE_API_KEY=k\nFRAPPE_API_SECRET=s\n"
    result, _, env_file = _run_on_an_existing_site(
        tmp_path, "15.129.2", "15.129.2", settings=settings, records=[COMPANY_RECORD, USER_RECORD], key=key
    )
    assert "5. Integration user" in result.stdout
    assert ("Kept the existing API key pair" in result.stdout) is kept
    assert ("FRAPPE_API_KEY=k\n" in env_file.read_text()) is kept
    assert ("FRAPPE_API_KEY=new-key\n" in env_file.read_text()) is not kept


def test_a_setup_that_stopped_before_the_account_settings_is_finished(tmp_path):
    settings = "FRAPPE_URL=http://127.0.0.1:8080\nFRAPPE_API_KEY=k\nFRAPPE_API_SECRET=s\n"
    result, _, _ = _run_on_an_existing_site(tmp_path, "15.129.2", "15.129.2", settings=settings)
    assert "4. Setup wizard" in result.stdout


@pytest.mark.parametrize("records", [[], [COMPANY_RECORD], [USER_RECORD]])
def test_settings_left_over_from_a_deleted_sandbox_do_not_count_as_set_up(tmp_path, records):
    settings = (
        "FRAPPE_URL=http://127.0.0.1:8080\nFRAPPE_API_KEY=k\nFRAPPE_API_SECRET=s\nFRAPPE_COMPANY='Arc Demo Inc'\n"
    )
    result, _, _ = _run_on_an_existing_site(tmp_path, "15.129.2", "15.129.2", settings=settings, records=records)
    assert "already set up" not in result.stdout and "4. Setup wizard" in result.stdout
