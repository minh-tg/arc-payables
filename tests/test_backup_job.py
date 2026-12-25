"""Backups that run by themselves, a warning when they stop, and a copy that only its owner can read."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_backup import _live_database
from test_console_claims import _run

from arc_payables import backup
from arc_payables.alerting import evaluate_alerts
from arc_payables.api import create_app
from arc_payables.attention import build_attention
from arc_payables.backup import backup_status, create_backup, newest_good_backup, prune_backups
from arc_payables.metrics import collect, render
from arc_payables.settings import Settings
from arc_payables.store import SQLiteEvidenceStore

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 24, 12, tzinfo=UTC)
OLD = NOW - timedelta(days=30)


def _at(moment):
    return lambda: moment


def _rights(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _settings(tmp_path, **values):
    settings = Settings(_env_file=None, backup_directory=tmp_path / "backups", **values)
    # Only the kind of provider matters here, and a real one would ask for its keys.
    object.__setattr__(settings, "payment_provider", "circle")
    return settings


# Who can read it


def test_only_the_owner_can_read_a_new_database(tmp_path):
    before = os.umask(0o022)
    try:
        store = SQLiteEvidenceStore(tmp_path / "new.sqlite3")
        store.initialize()
        with store._connect() as connection:
            connection.execute("CREATE TABLE t (x)")
            files = sorted(tmp_path.glob("new.sqlite3*"))
            assert len(files) == 3, "the database and its two WAL files"
            assert {_rights(path) for path in files} == {0o600}
    finally:
        os.umask(before)


def test_an_existing_database_is_closed_to_others_at_the_next_start(tmp_path):
    path = tmp_path / "old.sqlite3"
    SQLiteEvidenceStore(path).initialize()
    path.chmod(0o644)
    SQLiteEvidenceStore(path).initialize()
    assert _rights(path) == 0o600


def test_nobody_else_can_read_a_backup_while_it_is_written(tmp_path, monkeypatch):
    store, _ = _live_database(tmp_path, settle=False)
    seen = []
    verify = backup.verify_database
    monkeypatch.setattr(
        backup, "verify_database", lambda path, **kw: (seen.append(_rights(path)), verify(path, **kw))[1]
    )
    before = os.umask(0o022)
    try:
        result = create_backup(store.path, tmp_path / "backups")
    finally:
        os.umask(before)
    assert seen == [0o600]
    assert (_rights(result.path), _rights(result.manifest_path)) == (0o600, 0o600)


# The job


def test_the_job_goes_on_after_a_failure_and_tries_again_soon(tmp_path, monkeypatch):
    store, _ = _live_database(tmp_path, settle=False)
    missing = tmp_path / "gone.sqlite3"
    waits = []

    class Stopped(Exception):
        pass

    def sleep(seconds):
        waits.append(round(seconds / 60))
        if len(waits) == 1:
            shutil.copy(store.path, missing)
        else:
            raise Stopped

    monkeypatch.setattr(backup.time, "sleep", sleep)
    with pytest.raises(Stopped):
        backup.main(["--database", str(missing), "--destination", str(tmp_path / "b"), "--every-minutes", "15"])
    assert waits == [1, 15]
    assert newest_good_backup(tmp_path / "b") is not None


def test_copies_that_a_broken_hook_leaves_behind_do_not_fill_the_disk(tmp_path, monkeypatch):
    store, _ = _live_database(tmp_path, settle=False)
    folder = tmp_path / "backups"
    create_backup(store.path, folder, now=_at(OLD), hook="true")
    clock = iter(NOW + timedelta(minutes=15 * step) for step in range(5))
    make, waits = backup.create_backup, []
    monkeypatch.setattr(backup, "create_backup", lambda *a, **kw: make(*a, now=_at(next(clock)), **kw))

    class Stopped(Exception):
        pass

    def sleep(seconds):
        if seconds < 1:
            return  # Python itself, while it waits for the hook to end.
        waits.append(round(seconds / 60))
        if len(waits) == 5:
            raise Stopped

    monkeypatch.setattr(backup.time, "sleep", sleep)
    command = ["--database", str(store.path), "--destination", str(folder), "--every-minutes", "15", "--keep", "2"]
    with pytest.raises(Stopped):
        backup.main([*command, "--hook", "false"])
    assert waits == [15] * 5
    kept = sorted(path.name[13:28] for path in folder.glob("*.sqlite3"))
    assert kept == ["20261124T120000", "20261224T124500", "20261224T130000"], "the one that was copied away stays"
    assert newest_good_backup(folder) == OLD


def test_a_hook_that_cannot_start_or_hangs_leaves_no_backup_that_counts(tmp_path, monkeypatch):
    store, _ = _live_database(tmp_path, settle=False)
    with pytest.raises(backup.BackupNotShipped, match="could not start"):
        create_backup(store.path, tmp_path / "missing", hook="no-such-command-here")
    assert newest_good_backup(tmp_path / "missing") is None

    during = []

    class Hangs:
        def __init__(self, *args, **kwargs):
            during.append(newest_good_backup(tmp_path / "hangs"))
            raise PermissionError("not allowed")

    monkeypatch.setattr(backup.subprocess, "Popen", Hangs)
    with pytest.raises(backup.BackupNotShipped):
        create_backup(store.path, tmp_path / "hangs", hook="anything")
    assert during == [None], "it does not count while the hook runs either"


def test_a_full_disk_does_not_end_the_job(tmp_path, monkeypatch, capsys):
    def full(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(backup, "create_backup", full)
    assert backup.main(["--database", "x", "--destination", str(tmp_path)]) == 1
    assert "disk is full" in capsys.readouterr().err


def test_the_last_backup_of_each_day_stays_longer(tmp_path):
    store, _ = _live_database(tmp_path, settle=False)
    folder = tmp_path / "backups"
    for day in range(5):
        for hour in (8, 20):
            create_backup(store.path, folder, now=_at(NOW - timedelta(days=day) + timedelta(hours=hour - 12)))
    prune_backups(folder, 3, keep_days=4)
    kept = sorted(path.name[13:24] for path in folder.glob("*.sqlite3"))
    assert kept == ["20261221T20", "20261222T20", "20261223T20", "20261224T08", "20261224T20"]


# The warning


@pytest.mark.parametrize(("minutes", "overdue"), [(59, False), (61, True)])
def test_an_old_backup_is_overdue(tmp_path, minutes, overdue):
    store, _ = _live_database(tmp_path, settle=False)
    create_backup(store.path, tmp_path / "backups", now=_at(NOW - timedelta(minutes=minutes)))
    status = backup_status(_settings(tmp_path), OLD, NOW)
    assert (status["overdue"], status["age_seconds"]) == (overdue, minutes * 60)


def test_a_new_deployment_has_an_hour_for_its_first_backup(tmp_path):
    settings = _settings(tmp_path)
    assert not backup_status(settings, NOW - timedelta(minutes=5), NOW)["overdue"]
    assert backup_status(settings, NOW - timedelta(minutes=61), NOW)["overdue"]


def test_the_warning_can_be_turned_off_and_simulated_payments_need_no_backup(tmp_path):
    assert not backup_status(_settings(tmp_path, backup_alert_after_minutes=0), OLD, NOW)["overdue"]
    assert not backup_status(Settings(_env_file=None, backup_directory=tmp_path), OLD, NOW)["overdue"]


def test_a_backup_that_could_not_be_copied_away_or_has_no_manifest_does_not_count(tmp_path):
    store, _ = _live_database(tmp_path, settle=False)
    folder = tmp_path / "backups"
    create_backup(store.path, folder, now=_at(NOW - timedelta(hours=3)))
    with pytest.raises(backup.BackupError):
        create_backup(store.path, folder, now=_at(NOW - timedelta(hours=2)), hook="false")
    (folder / "arc-payables-20261224T113000Z.sqlite3").write_bytes(b"")
    (folder / "arc-payables-20261224T114500Z.sqlite3").write_bytes(b"")
    (folder / "arc-payables-20261224T114500Z.manifest.json").write_text("[]")
    assert newest_good_backup(folder) == NOW - timedelta(hours=3)


def test_someone_is_told_when_the_job_stopped(tmp_path):
    client = TestClient(
        create_app(settings=Settings(_env_file=None, database_path=tmp_path / "db", backup_directory=tmp_path / "b"))
    )
    workflow = client.app.state.workflow
    object.__setattr__(workflow.settings, "payment_provider", "circle")
    create_backup(tmp_path / "db", tmp_path / "b")
    codes = lambda: {  # noqa: E731
        alert.code
        for alert in evaluate_alerts(
            outcome="ok", consecutive_failures=0, snapshot=collect(workflow), settings=workflow.settings
        )
    }
    assert "backup_overdue" not in codes()
    assert client.get("/backups").json()["status"]["overdue"] is False

    for path in (tmp_path / "b").iterdir():
        path.unlink()
    create_backup(tmp_path / "db", tmp_path / "b", now=_at(datetime.now(UTC) - timedelta(hours=2)))
    assert "backup_overdue" in codes()
    assert client.get("/backups").json()["status"]["overdue"] is True
    assert "backup_overdue" in {item["code"] for item in build_attention(workflow)["items"]}
    assert "arc_payables_backup_overdue 1" in render(collect(workflow))


def test_the_automation_page_warns(tmp_path):
    _run(
        tmp_path,
        """
const { backupNote } = await import('./worker.js');
assert.equal(backupNote({overdue: false, newest_at: null}), null);
assert.match(text([backupNote({overdue: true, newest_at: null})]), /There is no backup yet/);
assert.match(text([backupNote({overdue: true, newest_at: '2026-12-24T10:00:00+00:00'})]), /last good backup is from .*2026/);
""",
    )


# The copy in another place


@pytest.fixture
def server(tmp_path):
    """The script with a stand-in for Compose that runs its command here instead of in the container."""
    if shutil.which("age") is None:
        pytest.skip("age is not installed")
    store, _ = _live_database(tmp_path)
    create_backup(store.path, tmp_path / "backups")
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "compose").write_text(
        '#!/usr/bin/env bash\nshift 5\nargs=("${@//\\/app\\/backups/'
        + str(tmp_path / "backups").replace("/", "\\/")
        + '}")\nexec "${args[@]}"\n'
    )
    # ssh runs the remote command in a shell on the other machine, starting in the home directory.
    (tools / "ssh").write_text(f'#!/usr/bin/env bash\ncd {tmp_path / "other"} && exec bash -c "$2"\n')
    for tool in tools.iterdir():
        tool.chmod(0o755)
    (tmp_path / "other" / "arc payables").mkdir(parents=True)
    made = subprocess.run(["age-keygen", "-o", tmp_path / "key"], capture_output=True, text=True, check=True)
    environment = {
        **os.environ,
        "PATH": f"{tools}:{os.environ['PATH']}",
        "COMPOSE": "compose",
        "BACKUP_RECIPIENT": made.stderr.split()[-1],
    }

    def copy(target, **extra):
        return subprocess.run(
            ["bash", ROOT / "deploy/arc-payables/copy-backup.sh"],
            env={**environment, "BACKUP_TARGET": str(target), **extra},
            capture_output=True,
            text=True,
        )

    return copy


@pytest.mark.parametrize("target", [None, "backup@other-host:arc payables", "backup@other-host:~/arc payables"])
def test_a_copy_from_the_other_place_can_be_restored(server, tmp_path, target):
    folder = tmp_path / "other" / "arc payables"
    target = target or folder
    done = server(target)
    assert done.returncode == 0, done.stderr
    (copy,) = folder.iterdir()
    assert copy.name.endswith(".tar.age") and _rights(copy) == 0o600
    assert b"SQLite format" not in copy.read_bytes()
    assert "already there" in server(target).stdout

    out = tmp_path / "restored"
    out.mkdir()
    plain = subprocess.run(["age", "-d", "-i", tmp_path / "key", copy], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-C", out, "-xf", "-"], input=plain, check=True)
    (database,) = out.glob("*.sqlite3")
    report = backup.restore_drill(database, out / "check.sqlite3")
    assert report["ok"] and report["database"]["counts"]["payments"] == 1


@pytest.mark.parametrize("over_ssh", [False, True])
def test_a_copy_that_broke_off_is_an_error_and_leaves_nothing_behind(server, tmp_path, over_ssh):
    folder = tmp_path / "other" / "arc payables"
    failed = server("backup@other-host:arc payables" if over_ssh else folder, BACKUP_RECIPIENT="age1wrong")
    assert failed.returncode == 1 and "did not arrive" in failed.stderr
    assert list(folder.iterdir()) == []


def test_without_a_backup_there_is_nothing_to_copy(server, tmp_path):
    for path in (tmp_path / "backups").iterdir():
        path.unlink()
    failed = server(tmp_path / "other")
    assert failed.returncode == 1 and "no backup" in failed.stderr
