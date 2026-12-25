"""The audit chain: append-only was not enough.

Events were already append-only by convention, but nothing stopped a rewrite of the table.
These tests treat the database as an adversary: they edit, delete and reorder rows directly
and require the verifier to notice.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import sqlite3
from pathlib import Path

import pytest
from eth_account import Account

from arc_payables.backup import verify_database
from arc_payables.currency import USDCOnlyConverter
from arc_payables.mock_adapters import MockAccountingConnector
from arc_payables.policy import DeterministicPolicy
from arc_payables.security import EIP712PermitSigner, recover_digest_signer
from arc_payables.seed import seed_demo
from arc_payables.service import APWorkflow
from arc_payables.settings import Settings
from arc_payables.store import GENESIS_HASH, SQLiteEvidenceStore

POLICY_KEY = "0x" + "11" * 32


def _runtime(tmp_path: Path, *, signed: bool = True):
    settings = Settings(_env_file=None, database_path=tmp_path / "audit.sqlite3")
    signer = EIP712PermitSigner(POLICY_KEY)
    store = SQLiteEvidenceStore(settings.database_path, audit_signer=signer if signed else None)
    store.initialize()
    legitimate_id, suspicious_id = seed_demo(store)
    accounting = MockAccountingConnector(store)
    from arc_payables.mock_adapters import MockPaymentProvider

    payment = MockPaymentProvider(store)
    workflow = APWorkflow(
        store, accounting, payment, signer, DeterministicPolicy(settings, USDCOnlyConverter()), settings
    )
    workflow.evaluate(legitimate_id)
    workflow.submit_payment(legitimate_id)
    return store, legitimate_id, suspicious_id


def test_an_older_database_keeps_its_history_unchanged(tmp_path):
    """The table is copied so that an entry can do without an invoice. No signed entry may change on the way."""
    root = Path(__file__).resolve().parents[1]
    current = _runtime(tmp_path)[0]
    before = _chain_rows(current)
    old = tmp_path / "old.sqlite3"
    with contextlib.closing(sqlite3.connect(old)) as db, contextlib.closing(sqlite3.connect(current.path)) as source:
        for path in sorted((root / "migrations").glob("*.sql"))[:13]:
            db.executescript(path.read_text())
        db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT)")
        for path in sorted((root / "migrations").glob("*.sql"))[:13]:
            db.execute("INSERT INTO schema_migrations VALUES(?,'then')", (path.name,))
        for table in ("invoices", "audit_events"):
            rows = source.execute(f"SELECT * FROM {table}").fetchall()
            columns = [column[1] for column in source.execute(f"PRAGMA table_info({table})")]
            marks = ",".join("?" * len(columns))
            db.executemany(f"INSERT INTO {table}({','.join(columns)}) VALUES({marks})", rows)
        assert [c[3] for c in db.execute("PRAGMA table_info(audit_events)") if c[1] == "invoice_id"] == [1]
        db.commit()

    store = SQLiteEvidenceStore(old, audit_signer=EIP712PermitSigner(POLICY_KEY))
    store.initialize()
    store.initialize()

    assert _chain_rows(store) == before
    assert store.verify_audit_chain()["ok"]
    with store._connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        store._append_event(connection, None, "PAYMENTS_STOPPED", "STOPPED", {})
    assert _chain_rows(store)[-1]["id"] == before[-1]["id"] + 1
    assert store.verify_audit_chain()["checked"] == len(before) + 1
    assert verify_database(old)["audit"]["ok"]


def _chain_rows(store: SQLiteEvidenceStore) -> list[dict]:
    with store._connect() as connection:
        return [dict(row) for row in connection.execute("SELECT * FROM audit_events ORDER BY id").fetchall()]


def _evaluate_suspicious(store, suspicious_id: str) -> None:
    """Append more events through a real workflow decision."""
    from arc_payables.currency import USDCOnlyConverter
    from arc_payables.mock_adapters import MockAccountingConnector, MockPaymentProvider
    from arc_payables.policy import DeterministicPolicy
    from arc_payables.service import APWorkflow
    from arc_payables.settings import Settings

    signer = EIP712PermitSigner(POLICY_KEY)
    settings = Settings(_env_file=None, database_path=store.path)
    APWorkflow(
        store,
        MockAccountingConnector(store),
        MockPaymentProvider(store),
        signer,
        DeterministicPolicy(settings, USDCOnlyConverter()),
        settings,
    ).evaluate(suspicious_id)


def test_a_normal_flow_produces_a_verifiable_signed_chain(tmp_path):
    store, _, _ = _runtime(tmp_path)
    result = store.verify_audit_chain()
    assert result["ok"] is True
    assert result["length"] == result["checked"] > 0
    assert result["signed"] == result["checked"]
    assert result["unchained_prefix"] == 0
    assert result["signature_anchor"] == "configured_signer"
    assert result["head"] and result["head"] != GENESIS_HASH


def test_each_entry_links_to_the_previous_one(tmp_path):
    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    assert rows[0]["prev_hash"] == GENESIS_HASH
    for previous, current in itertools.pairwise(rows):
        assert current["prev_hash"] == previous["event_hash"]


def test_the_chain_head_changes_as_events_are_appended(tmp_path):
    store, _, suspicious_id = _runtime(tmp_path)
    head = store.audit_head()
    length = len(_chain_rows(store))
    _evaluate_suspicious(store, suspicious_id)
    assert store.audit_head() != head
    assert len(_chain_rows(store)) > length


def test_an_edited_payload_is_detected(tmp_path):
    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    target = rows[len(rows) // 2]
    payload = json.loads(target["payload_json"])
    payload["tampered"] = True
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET payload_json=? WHERE id=?", (json.dumps(payload), target["id"]))
    result = store.verify_audit_chain()
    assert result["ok"] is False and result["first_broken_id"] == target["id"]
    assert result["reason"] == "entry_contents_do_not_match_its_hash"


def test_a_deleted_entry_is_detected(tmp_path):
    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    with store._connect() as connection:
        connection.execute("DELETE FROM audit_events WHERE id=?", (rows[1]["id"],))
    result = store.verify_audit_chain()
    assert result["ok"] is False
    assert result["reason"] == "prev_hash_does_not_match_the_previous_entry"


def test_a_reordered_entry_is_detected(tmp_path):
    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    # Swap the contents of two neighbouring entries, leaving their hashes in place.
    with store._connect() as connection:
        connection.execute(
            "UPDATE audit_events SET payload_json=?, event_type=? WHERE id=?",
            (rows[2]["payload_json"], rows[2]["event_type"], rows[1]["id"]),
        )
    result = store.verify_audit_chain()
    assert result["ok"] is False and result["first_broken_id"] == rows[1]["id"]


def test_a_rewritten_chain_without_the_key_is_detected(tmp_path):
    """An attacker who recomputes every hash consistently still cannot forge the signatures."""
    store, _, _ = _runtime(tmp_path)
    attacker = EIP712PermitSigner("0x" + "22" * 32)
    rows = _chain_rows(store)
    with store._connect() as connection:
        previous = GENESIS_HASH
        for row in rows:
            entry = {
                "invoice_id": row["invoice_id"],
                "event_type": row["event_type"],
                "state": row["state"],
                "payload_json": row["payload_json"],
                "created_at": row["created_at"],
                "prev_hash": previous,
            }
            from arc_payables.store import _event_digest

            digest = _event_digest(entry)
            event_hash = "0x" + digest.hex()
            # Perfectly consistent hashes, signed by a key that is not the authorized one.
            connection.execute(
                "UPDATE audit_events SET prev_hash=?, event_hash=?, signature=?, signer=? WHERE id=?",
                (previous, event_hash, attacker.sign_digest(digest), attacker.address, row["id"]),
            )
            previous = event_hash
    result = store.verify_audit_chain()
    # The chain is self-consistent, but the recorded signer is not the configured one.
    assert result["ok"] is False
    assert result["reason"] in {
        "signature_is_not_from_the_configured_signer",
        "recorded_signer_is_not_the_configured_signer",
    }


def test_an_unsigned_chain_verifies_but_reports_no_signatures(tmp_path):
    store, _, _ = _runtime(tmp_path, signed=False)
    result = store.verify_audit_chain()
    assert result["ok"] is True
    assert result["signed"] == 0


def test_a_legacy_unchained_prefix_is_surfaced(tmp_path):
    store, _, _ = _runtime(tmp_path, signed=False)
    rows = _chain_rows(store)
    with store._connect() as connection:
        connection.execute(
            "UPDATE audit_events SET prev_hash=NULL, event_hash=NULL, signature=NULL, signer=NULL WHERE id=?",
            (rows[0]["id"],),
        )
    result = store.verify_audit_chain()
    # The first entry is now unchained, which is reported rather than silently accepted.
    assert result["ok"] is False and result["first_broken_id"] == rows[1]["id"]


def test_recovered_signer_matches_the_configured_key(tmp_path):
    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    signer = EIP712PermitSigner(POLICY_KEY)
    assert (
        recover_digest_signer(bytes.fromhex(rows[0]["event_hash"][2:]), rows[0]["signature"]).lower()
        == signer.address.lower()
    )
    assert all(row["signer"].lower() == signer.address.lower() for row in rows)


def test_the_verify_endpoint_reports_the_chain(tmp_path):
    from fastapi.testclient import TestClient

    from arc_payables.api import create_app

    settings = Settings(_env_file=None, database_path=tmp_path / "endpoint.sqlite3", api_key="test-key")
    app = create_app(settings=settings)
    client = TestClient(app)
    assert client.get("/audit/verify").status_code == 401
    response = client.get("/audit/verify", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["signed"] == body["checked"]


def test_a_corrupted_signature_byte_is_detected(tmp_path):
    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    target = rows[1]
    sig = target["signature"]
    corrupted_char = "0" if sig[-1] != "0" else "1"
    corrupted_sig = sig[:-1] + corrupted_char
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET signature=? WHERE id=?", (corrupted_sig, target["id"]))
    result = store.verify_audit_chain()
    assert result["ok"] is False
    assert result["first_broken_id"] == target["id"]
    assert result["reason"] == "signature_is_not_from_the_configured_signer"


def test_a_tampered_metadata_field_is_detected(tmp_path):
    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    target = rows[0]
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET event_type='FORGED_EVENT' WHERE id=?", (target["id"],))
    result = store.verify_audit_chain()
    assert result["ok"] is False
    assert result["first_broken_id"] == target["id"]
    assert result["reason"] == "entry_contents_do_not_match_its_hash"


def test_the_verify_endpoint_reports_tampered_audit_chain_with_broken_id(tmp_path):
    from fastapi.testclient import TestClient

    from arc_payables.api import create_app

    store, _, _ = _runtime(tmp_path)
    rows = _chain_rows(store)
    target = rows[1]
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET event_type='FORGED_TYPE' WHERE id=?", (target["id"],))

    settings = Settings(_env_file=None, database_path=store.path, api_key="test-key")
    signer = EIP712PermitSigner(POLICY_KEY)
    app = create_app(settings=settings, store=store, signer=signer)
    client = TestClient(app)
    response = client.get("/audit/verify", headers={"X-API-Key": "test-key"})
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["first_broken_id"] == target["id"]
    assert body["reason"] == "entry_contents_do_not_match_its_hash"


def _rewrite_without_signatures(store: SQLiteEvidenceStore, *, first: int) -> None:
    """What someone with the database file but without the signing key can do."""
    from arc_payables.store import _event_digest

    rows = _chain_rows(store)
    previous = rows[first]["prev_hash"]
    with store._connect() as connection:
        for row in rows[first:]:
            payload = json.dumps({"forged": row["id"]}) if row is rows[first] else row["payload_json"]
            digest = _event_digest({**row, "payload_json": payload, "prev_hash": previous})
            event_hash = "0x" + digest.hex()
            connection.execute(
                "UPDATE audit_events SET payload_json=?, prev_hash=?, event_hash=?, signature=NULL, signer=NULL "
                "WHERE id=?",
                (payload, previous, event_hash, row["id"]),
            )
            previous = event_hash


@pytest.mark.parametrize("first", [0, 2])
def test_a_rewrite_that_drops_the_signatures_is_detected(tmp_path, first):
    store, _, _ = _runtime(tmp_path)
    broken = _chain_rows(store)[first]["id"]
    _rewrite_without_signatures(store, first=first)

    result = store.verify_audit_chain()

    assert (result["ok"], result["reason"], result["first_broken_id"]) == (False, "signature_is_missing", broken)


def test_an_entry_taken_out_of_the_chain_is_detected(tmp_path):
    store, _, _ = _runtime(tmp_path)
    last = _chain_rows(store)[-1]["id"]
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET event_hash=NULL, payload_json='{}' WHERE id=?", (last,))

    result = store.verify_audit_chain()
    backup = verify_database(Path(store.path))["audit"]

    for report in (result, backup):
        assert (report["ok"], report["reason"]) == (False, "entry_is_not_in_the_chain")
        assert report["first_broken_id"] == last


def test_a_backup_with_signatures_removed_part_way_is_detected(tmp_path):
    """The backup check has no key, so it can only tell that signing stopped."""
    store, _, _ = _runtime(tmp_path)
    assert verify_database(Path(store.path))["audit"]["ok"]
    _rewrite_without_signatures(store, first=2)
    assert verify_database(Path(store.path))["audit"]["reason"] == "signature_is_missing"


def test_the_seed_command_signs_its_entries(tmp_path, monkeypatch):
    from arc_payables import seed
    from arc_payables.runtime import build_workflow

    settings = Settings(_env_file=None, database_path=tmp_path / "seeded.sqlite3")
    monkeypatch.setattr(seed, "get_settings", lambda: settings)
    monkeypatch.setattr("sys.argv", ["arc-payables-seed"])
    seed.main()
    result = build_workflow(settings).store.verify_audit_chain()
    assert result["ok"] and result["signed"] == result["checked"] == 2


def test_a_history_with_all_hashes_cleared_is_detected(tmp_path):
    store, _, suspicious_id = _runtime(tmp_path)
    first = _chain_rows(store)[0]["id"]
    with store._connect() as connection:
        connection.execute(
            "UPDATE audit_events SET event_hash=NULL, prev_hash=NULL, signature=NULL, signer=NULL, payload_json='{}'"
        )
    for _ in range(2):
        result = store.verify_audit_chain()
        assert (result["ok"], result["reason"]) == (False, "entry_is_not_in_the_chain")
        assert result["first_broken_id"] == first
        _evaluate_suspicious(store, suspicious_id)


@pytest.mark.parametrize("live", [{"payment_provider": "local"}, {"accounting_provider": "frappe"}])
def test_the_seed_command_refuses_a_live_deployment(tmp_path, monkeypatch, capsys, live):
    from arc_payables import seed

    path = tmp_path / "live.sqlite3"
    monkeypatch.setattr(seed, "get_settings", lambda: Settings(_env_file=None, database_path=path, **live))
    monkeypatch.setattr("sys.argv", ["arc-payables-seed"])
    with pytest.raises(SystemExit):
        seed.main()
    assert "only for a mock deployment" in capsys.readouterr().err
    assert not path.exists()


def test_a_backup_with_an_edited_entry_is_detected(tmp_path):
    store, _, _ = _runtime(tmp_path)
    target = _chain_rows(store)[1]["id"]
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET payload_json='{}' WHERE id=?", (target,))
    report = verify_database(Path(store.path))
    assert (report["ok"], report["audit"]["first_broken_id"]) == (False, target)
    assert report["audit"]["reason"] == "entry_contents_do_not_match_its_hash"


def test_the_seed_command_refuses_a_database_signed_by_another_key(tmp_path, monkeypatch, capsys):
    from arc_payables import seed

    store, _, _ = _runtime(tmp_path)
    before = _chain_rows(store)
    monkeypatch.setattr(seed, "get_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr("sys.argv", ["arc-payables-seed", "--db", str(store.path)])
    with pytest.raises(SystemExit):
        seed.main()
    assert "not from a mock deployment" in capsys.readouterr().err
    assert _chain_rows(store) == before


def test_each_signature_is_recovered_once_and_a_later_edit_is_still_found(tmp_path, monkeypatch):
    """The console verifies the whole history on every page, and one recovery takes milliseconds."""
    store, _, _ = _runtime(tmp_path)
    recovered = []
    recover = Account.recover_message
    monkeypatch.setattr(
        Account, "recover_message", lambda *args, **kwargs: recovered.append(1) or recover(*args, **kwargs)
    )
    first = store.verify_audit_chain()
    assert first["ok"] and len(recovered) == first["signed"] > 1
    assert store.verify_audit_chain() == first
    assert len(recovered) == first["signed"]

    rows = _chain_rows(store)
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET signature=? WHERE id=?", (rows[0]["signature"], rows[1]["id"]))
    assert store.verify_audit_chain()["reason"] == "signature_is_not_from_the_configured_signer"
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET payload_json='{}' WHERE id=?", (rows[0]["id"],))
    assert store.verify_audit_chain()["reason"] == "entry_contents_do_not_match_its_hash"


@pytest.mark.parametrize(
    "signature",
    [
        "0x" + "00" * 65,
        "0x" + "ff" * 65,
        "0x" + "11" * 64 + "63",
        "0x" + "ff" * 32 + "11" * 32 + "1b",
        "0x" + "00" * 64 + "1b",
        "0x1234",
        "0x",
        "not hex",
    ],
    ids=["zeros", "ones", "bad-v", "large-r", "zero-r-and-s", "short", "empty", "not-hex"],
)
def test_a_signature_overwritten_with_garbage_is_reported_not_raised(tmp_path, signature):
    store, _, _ = _runtime(tmp_path)
    broken = _chain_rows(store)[1]["id"]
    with store._connect() as connection:
        connection.execute("UPDATE audit_events SET signature=? WHERE id=?", (signature, broken))

    result = store.verify_audit_chain()
    assert (result["ok"], result["first_broken_id"]) == (False, broken)
    assert result["reason"] == "signature_is_not_from_the_configured_signer"
    assert verify_database(Path(store.path))["audit"]["ok"] is False
