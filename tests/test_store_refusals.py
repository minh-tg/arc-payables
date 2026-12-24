"""Writes the database refuses, whoever asks for them."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from test_worker_planning import _queue

from arc_payables import store as store_module
from arc_payables.domain import utcnow
from arc_payables.service import WorkflowError
from arc_payables.store import InvoiceMovedOn, SQLiteEvidenceStore


def test_a_payment_settled_during_signing_makes_the_balance_check_stale(tmp_path, monkeypatch):
    """Either invoice fits above the reserve, both do not. The first one is confirmed, so nothing is pending."""
    _, store, workflow, provider, discount, overdue = _queue(tmp_path)
    original = workflow.signer.sign

    def sign(permit):
        monkeypatch.setattr(workflow.signer, "sign", original)
        workflow.submit_payment(overdue.id)
        return original(permit)

    monkeypatch.setattr(workflow.signer, "sign", sign)
    with pytest.raises(WorkflowError) as refused:
        workflow.submit_payment(discount.id)

    assert refused.value.code == "payment_authorization_conflict"
    assert store.get_payment(overdue.id)["confirmation_status"] == "CONFIRMED"
    assert store.get_payment(discount.id) is None
    assert provider.submission_calls == 1


def test_a_request_key_used_for_another_invoice_is_refused(runtime):
    store = runtime["store"]
    invoice = store.get_invoice(runtime["legitimate_id"])
    first = replace(invoice, id="first", invoice_number="KEY-1")
    assert store.create_invoice(first, "one-key")[1] is True

    with pytest.raises(ValueError, match="already used with a different request"):
        store.create_invoice(replace(invoice, id="second", invoice_number="KEY-2"), "one-key")

    assert store.get_invoice("second") is None
    assert store.create_invoice(first, "one-key") == (first, False)


def test_a_rejection_that_does_not_stand_cannot_be_taken_back(runtime):
    store, invoice_id = runtime["store"], runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    before = store.review_position(invoice_id)

    with pytest.raises(InvoiceMovedOn, match="taken back already"):
        store.save_evaluation(invoice_id, {}, "ELIGIBLE", {}, reopening={"reviewer": "Ana", "note": "Again"})

    assert store.review_position(invoice_id) == before


def test_a_payment_that_was_never_authorized_cannot_be_updated(runtime):
    with pytest.raises(ValueError, match="Payment authorization does not exist"):
        runtime["store"].update_payment(runtime["legitimate_id"], {}, "SETTLED", "TEST_UPDATE")


def test_a_ledger_write_is_claimed_again_once_its_lease_has_run_out(runtime, monkeypatch):
    store, invoice_id, now = runtime["store"], runtime["legitimate_id"], utcnow()
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)
    claimed = {"erp_claimed_at": now.isoformat()}
    store.update_payment(invoice_id, claimed, "NEEDS_RECONCILIATION", "TEST_SETUP")

    monkeypatch.setattr(store_module, "utcnow", lambda: now + timedelta(seconds=119))
    assert store.claim_erp_writeback(invoice_id, 120) is False
    monkeypatch.setattr(store_module, "utcnow", lambda: now + timedelta(seconds=120))
    assert store.claim_erp_writeback(invoice_id, 120) is True


def test_a_payment_plan_ends_only_with_a_known_outcome(runtime):
    store = runtime["store"]
    plan_id = store.record_payment_plan({"ordered": [], "excluded": []}, "digest")
    with pytest.raises(ValueError, match="Unknown payment plan outcome"):
        store.finish_payment_plan(plan_id, "paid", {})
    store.finish_payment_plan(plan_id, "empty", {})


@pytest.mark.parametrize("amount_units", [0, -1])
def test_an_expected_receipt_needs_a_positive_amount(runtime, amount_units):
    receivable = {"external_id": "SINV-1", "amount_units": amount_units, "expected_date": "2027-01-31"}
    with pytest.raises(ValueError, match="must carry a positive amount"):
        runtime["store"].record_receivable(receivable)


def test_the_last_page_of_invoices_names_no_next_page(runtime):
    store = runtime["store"]
    total = len(store.list_invoices())
    ids, following, counted = store.invoice_page(total)
    assert (len(ids), following, counted) == (total, None, total)
    assert store.invoice_page(total - 1)[1] is not None


def _rows(store, sql: str, rows: list[tuple]) -> None:
    with store._connect() as connection:
        connection.execute("BEGIN")
        connection.executemany(sql, rows)
        connection.commit()


def test_a_sign_in_is_finished_once_and_forgotten_after_it_expires(runtime):
    store = runtime["store"]
    assert store.auth_finish_login("state", 300, 0) is True
    assert store.auth_finish_login("state", 300, 299) is False
    assert store.auth_finish_login("other", 600, 300) is True
    assert store.auth_finish_login("state", 300, 300) is False
    assert store.auth_finish_login("too-late", 300, 301) is False
    with store._connect() as connection:
        assert [row[0] for row in connection.execute("SELECT state_hash FROM auth_login_states")] == ["other"]


def test_a_deployment_secret_is_made_once_and_kept(runtime):
    store = runtime["store"]
    secret = store.deployment_secret("one")
    assert len(secret) == 64
    assert SQLiteEvidenceStore(store.path).deployment_secret("one") == secret
    assert store.deployment_secret("two") != secret


def test_at_most_10000_sessions_exist_at_once(runtime):
    store = runtime["store"]
    _rows(
        store,
        "INSERT INTO auth_sessions(session_hash,issuer,subject,authenticated_at,expires_at) VALUES (?,'i',?,0,300)",
        [(str(number), str(number)) for number in range(9999)],
    )
    store.auth_create_session("the-10000th", "i", "someone", 0, 300, 0)
    with pytest.raises(RuntimeError, match="Too many sessions"):
        store.auth_create_session("the-10001st", "i", "someone-else", 0, 300, 0)


def test_a_database_without_a_write_ahead_log_is_refused():
    with pytest.raises(RuntimeError, match="WAL mode is required"):
        SQLiteEvidenceStore(":memory:").initialize()


def test_a_migration_cut_off_in_the_middle_changes_nothing(tmp_path, monkeypatch):
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_cut.sql").write_text("CREATE TABLE a (id TEXT);\nCREATE TABLE b (id TEXT")
    monkeypatch.setattr(store_module, "__file__", str(tmp_path / "store.py"))
    store = SQLiteEvidenceStore(tmp_path / "cut.sqlite3")
    with pytest.raises(RuntimeError, match="Incomplete SQL migration: 001_cut.sql"):
        store.initialize()
    with store._connect() as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
