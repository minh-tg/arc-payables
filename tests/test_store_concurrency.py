"""SQLite must let the API read while the worker commits a write."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from arc_payables.store import SQLiteEvidenceStore


def test_initialize_persists_wal_mode(tmp_path: Path):
    store = SQLiteEvidenceStore(tmp_path / "wal.sqlite3")
    store.initialize()

    with store._connect() as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_reader_snapshot_does_not_block_worker_commit(tmp_path: Path):
    """Rollback journal mode would reject the writer's commit while this read snapshot is open."""
    store = SQLiteEvidenceStore(tmp_path / "concurrency.sqlite3")
    store.initialize()

    with store._connect() as reader, closing(sqlite3.connect(store.path, timeout=0, isolation_level=None)) as writer:
        reader.execute("BEGIN")
        assert reader.execute("SELECT COUNT(*) FROM worker_runs").fetchone()[0] == 0

        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT INTO worker_runs(started_at, finished_at, outcome, detail_json) VALUES (?, ?, ?, ?)",
            ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00", "ok", "{}"),
        )
        writer.commit()

        # The open reader keeps its original snapshot while the writer's commit is already durable.
        assert reader.execute("SELECT COUNT(*) FROM worker_runs").fetchone()[0] == 0
        reader.commit()
        assert reader.execute("SELECT COUNT(*) FROM worker_runs").fetchone()[0] == 1


def test_every_store_connection_is_closed_when_its_block_ends(tmp_path: Path, monkeypatch):
    """A sqlite3 connection used as a context manager commits but stays open; the store must close it."""
    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def recording_connect(*args, **kwargs):
        connection = real_connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", recording_connect)
    store = SQLiteEvidenceStore(tmp_path / "closed.sqlite3")
    store.initialize()
    with store._connect() as connection:
        connection.execute("SELECT 1")
    with pytest.raises(RuntimeError), store._connect():
        raise RuntimeError("a failed unit of work still closes its connection")

    assert opened
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")
