"""A payment that fails on the blockchain still costs its network fee, and that belongs in the books too."""

from __future__ import annotations

from datetime import timedelta

import pytest

from arc_payables import worker
from arc_payables.audit_log import list_payments, payment_report
from arc_payables.domain import PaymentStatus, PaymentSubmission, WorkflowState, utcnow
from arc_payables.metrics import collect

TX = "0x" + "ab" * 32
FAILED = WorkflowState.FAILED.value


def _fail(runtime, **result) -> str:
    invoice_id = runtime["legitimate_id"]
    answer = PaymentSubmission(PaymentStatus.FAILED, failure_code="TRANSACTION_REVERTED", **result)
    real, runtime["payment"].submit_authorized = runtime["payment"].submit_authorized, lambda *a, **k: answer
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)
    runtime["payment"].submit_authorized = real
    return invoice_id


def _events(runtime, invoice_id) -> list[str]:
    return [event["type"] for event in runtime["store"].events(invoice_id) if "FEE" in event["type"]]


def _writeback(runtime):
    report = worker.run_pass(runtime["workflow"])
    return next(step for step in report.steps if step.name == "writeback")


def _due_now(runtime) -> None:
    with runtime["store"]._connect() as connection:
        past = (utcnow() - timedelta(seconds=1)).isoformat()
        connection.execute("UPDATE failed_fee_bookings SET next_attempt_at=?", (past,))


def test_the_fee_of_a_failed_payment_is_booked_once(runtime):
    moved = utcnow() - timedelta(days=3)
    runtime["payment"].settled_at = lambda tx_hash: moved
    booked = []
    record = runtime["accounting"].record_fee
    runtime["accounting"].record_fee = lambda invoice, settlement: (
        booked.append(settlement),
        record(invoice, settlement),
    )[1]

    invoice_id = _fail(runtime, transaction_hash=TX, fee_units=4_200)
    _due_now(runtime)
    assert _writeback(runtime).acted == 0

    assert [(s.transaction_hash, s.fee_units, s.amount_units, s.settled_at) for s in booked] == [(TX, 4_200, 0, moved)]
    assert runtime["accounting"].entries == {}, "nothing was paid, so no payment is booked"
    assert runtime["store"].get_payment(invoice_id)["state"] == FAILED
    assert runtime["store"].get_state(invoice_id) == FAILED
    assert _events(runtime, invoice_id) == ["FAILED_PAYMENT_FEE_BOOKED"]


@pytest.mark.parametrize("result", [{"fee_units": 4_200}, {"transaction_hash": TX, "fee_units": 0}])
def test_a_failure_that_cost_nothing_books_nothing(runtime, result):
    invoice_id = _fail(runtime, **result)
    assert _writeback(runtime).examined == 0
    assert runtime["accounting"].fee_entries == {}
    assert _events(runtime, invoice_id) == []


def test_a_fee_the_books_refused_is_tried_again_by_the_worker(runtime):
    runtime["accounting"].fail_next_fee_write = True
    invoice_id = _fail(runtime, transaction_hash=TX, fee_units=4_200)
    assert _events(runtime, invoice_id) == ["FAILED_PAYMENT_FEE_NOT_BOOKED"]
    assert payment_report(runtime["workflow"], invoice_id)["ledger"]["error_code"] == "417"
    assert _writeback(runtime).examined == 0, "it waits before it asks again"

    _due_now(runtime)
    runtime["accounting"].fail_next_fee_write = True
    assert _writeback(runtime).failed == 1
    _due_now(runtime)
    assert _writeback(runtime).acted == 1
    assert runtime["accounting"].fee_entries[TX]["fee_units"] == 4_200


def test_a_lost_answer_does_not_book_the_fee_twice(runtime):
    runtime["accounting"].unsure_next_fee_write = True
    _fail(runtime, transaction_hash=TX, fee_units=4_200)
    assert len(runtime["accounting"].fee_entries) == 1
    _due_now(runtime)
    assert _writeback(runtime).acted == 1
    assert len(runtime["accounting"].fee_entries) == 1


def test_the_fee_of_a_replaced_attempt_is_still_booked(runtime):
    """The books were down, a person paid again, and only then the worker gets to the first fee."""
    from test_payment_retry import _expire_permit

    runtime["accounting"].fail_next_fee_write = True
    invoice_id = _fail(runtime, transaction_hash=TX, fee_units=4_200)
    _expire_permit(runtime, invoice_id)
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)
    assert runtime["store"].get_state(invoice_id) == WorkflowState.ERP_RECORDED.value
    assert TX not in runtime["accounting"].fee_entries

    _due_now(runtime)
    assert _writeback(runtime).acted == 1
    assert runtime["accounting"].fee_entries[TX]["fee_units"] == 4_200
    assert runtime["store"].get_state(invoice_id) == WorkflowState.ERP_RECORDED.value


def test_only_one_of_two_processes_books_the_fee(runtime):
    from arc_payables.store import SQLiteEvidenceStore

    invoice_id = runtime["legitimate_id"]
    runtime["accounting"].fail_next_fee_write = True
    assert _fail(runtime, transaction_hash=TX, fee_units=4_200) == invoice_id
    _due_now(runtime)
    other = SQLiteEvidenceStore(runtime["settings"].database_path)
    assert runtime["store"].claim_failed_fee(TX, lease_seconds=60) is True
    assert other.claim_failed_fee(TX, lease_seconds=60) is False


def test_a_fee_the_provider_could_not_name_is_asked_for_again(runtime):
    asked = []
    answer = PaymentSubmission(PaymentStatus.FAILED, TX)

    def inspect(payment):
        asked.append(payment["provider_transaction_id"])
        return answer

    runtime["payment"].inspect_payment = inspect
    invoice_id = _fail(runtime, transaction_hash=TX)
    assert (asked, _events(runtime, invoice_id)) == ([TX], [])

    _due_now(runtime)
    step = _writeback(runtime)
    assert (step.failed, step.acted) == (0, 0), "not knowing yet is no fault"
    answer = PaymentSubmission(PaymentStatus.FAILED, TX, fee_units=4_200)
    _due_now(runtime)
    assert _writeback(runtime).acted == 1
    assert runtime["accounting"].fee_entries[TX]["fee_units"] == 4_200
    shown = runtime["workflow"].get_invoice(invoice_id)["payment"]
    assert (shown["fee_units"], shown["erp_fee_status"], shown["erp_fee_entry_id"]) == (
        4_200,
        "RECORDED",
        "JV-MOCK-00001",
    )
    log = list_payments(runtime["workflow"])
    assert (log["payments"][0]["erp_fee_entry_id"], log["totals"]["fees_usdc"]) == ("JV-MOCK-00001", "0.0042")
    report = payment_report(runtime["workflow"], invoice_id)
    assert (report["settlement"]["fee_units"], report["ledger"]["fee_entry"]) == (4_200, "JV-MOCK-00001")
    assert float(collect(runtime["workflow"])["payment_fee_usdc_total"]) == 0.0042


def test_the_fee_is_booked_even_if_another_transaction_paid_in_the_end(runtime):
    runtime["accounting"].fail_next_fee_write = True
    invoice_id = _fail(runtime, transaction_hash=TX, fee_units=4_200)
    other = "0x" + "cd" * 32
    runtime["store"].update_payment(
        invoice_id,
        {"transaction_hash": other, "fee_units": 100, "confirmation_status": "CONFIRMED"},
        WorkflowState.CONFIRMED.value,
        "TEST",
    )
    _due_now(runtime)
    _writeback(runtime)
    assert {tx: entry["fee_units"] for tx, entry in runtime["accounting"].fee_entries.items()} == {
        TX: 4_200,
        other: 100,
    }
    assert runtime["workflow"].get_invoice(invoice_id)["payment"]["fee_units"] == 100


def test_the_fee_of_a_failed_transaction_is_not_taken_for_the_one_that_paid(runtime):
    """The transaction that paid was found, but its own fee could not be read yet."""
    from test_payment_retry import _expire_permit

    invoice_id = _fail(runtime, transaction_hash=TX, fee_units=4_200)
    _expire_permit(runtime, invoice_id)
    payment_id = runtime["store"].get_payment(invoice_id)["payment_id"]
    other = "0x" + "cd" * 32
    runtime["payment"].deferred_fee = True
    runtime["payment"]._payments_by_id[payment_id] = PaymentSubmission(PaymentStatus.CONFIRMED, other)
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)

    payment = runtime["store"].get_payment(invoice_id)
    assert (payment["transaction_hash"], payment["confirmation_status"]) == (other, "CONFIRMED")
    assert payment["fee_units"] is None
    assert list(runtime["accounting"].fee_entries) == [TX]


def test_an_old_fee_is_not_dated_today_when_its_block_cannot_be_read(runtime):
    booked = []
    record = runtime["accounting"].record_fee
    runtime["accounting"].fail_next_fee_write = True
    invoice_id = _fail(runtime, transaction_hash=TX, fee_units=4_200)
    authorized = utcnow() - timedelta(days=60)
    with runtime["store"]._connect() as connection:
        connection.execute(
            "UPDATE failed_fee_bookings SET payment_json=json_set(payment_json,'$.authorized_at',?)",
            (authorized.isoformat(),),
        )
    runtime["accounting"].record_fee = lambda invoice, settlement: (
        booked.append(settlement.settled_at),
        record(invoice, settlement),
    )[1]
    runtime["payment"].settled_at = lambda tx_hash: None
    _due_now(runtime)
    _writeback(runtime)
    assert booked == [authorized]
    assert runtime["store"].get_payment(invoice_id)["state"] == FAILED


def test_a_connector_that_cannot_book_yet_is_not_asked(runtime):
    runtime["accounting"].writeback_blocker = lambda: "ACCOUNTING_MAPPING_INCOMPLETE"
    invoice_id = _fail(runtime, transaction_hash=TX, fee_units=4_200)
    assert _writeback(runtime).skipped >= 1
    assert _events(runtime, invoice_id) == []
    runtime["accounting"].writeback_blocker = lambda: None
    assert _writeback(runtime).acted == 1


def test_the_remark_does_not_claim_that_the_supplier_was_paid():
    from decimal import Decimal

    from arc_payables.accounting import compute_fee_expense

    remark = compute_fee_expense(
        4_200,
        company_currency="USD",
        source_currency="USDC",
        smallest_unit=Decimal("0.01"),
        tx_hash=TX,
        supplier_amount_units=0,
    ).remark
    assert "the failed payment in transaction " + TX in remark
    assert "The supplier received nothing" in remark
    assert "exactly" not in remark
