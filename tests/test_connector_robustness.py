"""A plug-in connector's own failures never break a payment that already settled.

The writeback runs plug-in code after the money moved. Whatever that code raises or omits, the
settlement stays confirmed and the ledger step is recorded as a failure to retry, not a crash.
"""

from __future__ import annotations

from arc_payables import worker
from arc_payables.domain import WorkflowState


def _settle(runtime) -> str:
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    return invoice_id


def test_a_blocker_check_that_raises_is_a_writeback_failure_not_a_crash(runtime, monkeypatch):
    def broken():
        raise TimeoutError("token endpoint timed out")

    monkeypatch.setattr(runtime["accounting"], "writeback_blocker", broken)
    invoice_id = _settle(runtime)

    response = runtime["client"].post(f"/invoices/{invoice_id}/payment")

    assert response.status_code == 200
    payment = runtime["store"].get_payment(invoice_id)
    assert payment["confirmation_status"] == "CONFIRMED"
    assert payment["erp_status"] == "PENDING" and payment["erp_next_attempt_at"]


def test_a_connector_without_a_blocker_method_is_treated_as_ready(runtime, monkeypatch):
    monkeypatch.delattr(type(runtime["accounting"]), "writeback_blocker")
    invoice_id = _settle(runtime)

    runtime["workflow"].submit_payment(invoice_id)

    assert runtime["store"].get_state(invoice_id) == WorkflowState.ERP_RECORDED.value


def test_a_plugin_blocker_is_not_retried_on_every_pass(runtime):
    """The worker skips a blocked writeback, whatever code the connector chose."""
    runtime["accounting"]._writeback_blocker = "XERO_NOT_AUTHORIZED"
    invoice_id = _settle(runtime)
    runtime["workflow"].submit_payment(invoice_id)

    for _ in range(3):
        worker.run_pass(runtime["workflow"])

    disabled = [e for e in runtime["store"].events(invoice_id) if e["type"] == "ERP_WRITEBACK_DISABLED"]
    assert len(disabled) == 1
    assert runtime["store"].get_payment(invoice_id)["erp_error_code"] == "XERO_NOT_AUTHORIZED"


def test_a_cleared_blocker_lets_a_manual_retry_book_the_payment(runtime):
    runtime["accounting"]._writeback_blocker = "XERO_NOT_AUTHORIZED"
    invoice_id = _settle(runtime)
    runtime["workflow"].submit_payment(invoice_id)

    runtime["accounting"]._writeback_blocker = None
    runtime["client"].post(f"/invoices/{invoice_id}/payment/erp-writeback")

    payment = runtime["store"].get_payment(invoice_id)
    assert runtime["store"].get_state(invoice_id) == WorkflowState.ERP_RECORDED.value
    assert not payment.get("erp_blocked")


def test_once_the_blocker_clears_a_transient_failure_is_retried_by_the_worker(runtime):
    """Fixing the connector and hitting a passing outage must not leave the payment unbooked for good."""
    from arc_payables.worker import _needs_writeback

    runtime["accounting"]._writeback_blocker = "XERO_NOT_AUTHORIZED"
    invoice_id = _settle(runtime)
    runtime["workflow"].submit_payment(invoice_id)

    runtime["accounting"]._writeback_blocker = None
    runtime["accounting"].fail_next_write = True  # the ledger has a passing outage on the retry
    runtime["client"].post(f"/invoices/{invoice_id}/payment/erp-writeback")

    payment = runtime["store"].get_payment(invoice_id)
    assert not payment.get("erp_blocked")
    assert _needs_writeback(payment, runtime["store"].get_state(invoice_id)) is True


def test_a_fee_failure_after_an_erpnext_blocker_cleared_is_retried(runtime):
    """ERPNext's own blocker code must not keep a later, passing failure out of the worker."""
    from arc_payables.worker import _needs_writeback

    runtime["payment"].fee_units = 5_000
    runtime["accounting"]._writeback_blocker = "ACCOUNTING_MAPPING_INCOMPLETE"
    invoice_id = _settle(runtime)
    runtime["workflow"].submit_payment(invoice_id)

    runtime["accounting"]._writeback_blocker = None
    runtime["accounting"].fail_next_fee_write = True
    runtime["client"].post(f"/invoices/{invoice_id}/payment/erp-writeback")

    payment = runtime["store"].get_payment(invoice_id)
    assert payment["erp_fee_status"] == "FAILED"
    assert payment.get("erp_error_code") != "ACCOUNTING_MAPPING_INCOMPLETE"
    assert _needs_writeback(payment, runtime["store"].get_state(invoice_id)) is True


def test_a_raising_blocker_check_on_a_blocked_payment_is_retried(runtime, monkeypatch):
    from arc_payables.worker import _needs_writeback

    runtime["accounting"]._writeback_blocker = "XERO_NOT_AUTHORIZED"
    invoice_id = _settle(runtime)
    runtime["workflow"].submit_payment(invoice_id)

    def timing_out():
        raise TimeoutError("token endpoint timed out")

    monkeypatch.setattr(runtime["accounting"], "writeback_blocker", timing_out)
    runtime["client"].post(f"/invoices/{invoice_id}/payment/erp-writeback")

    payment = runtime["store"].get_payment(invoice_id)
    assert payment["erp_status"] == "PENDING"
    assert _needs_writeback(payment, runtime["store"].get_state(invoice_id)) is True


def test_a_raising_blocker_check_never_releases_another_writers_lease(runtime, monkeypatch):
    """The check runs before this call takes the claim, so its failure must not free someone else's."""
    runtime["accounting"]._writeback_blocker = "XERO_NOT_AUTHORIZED"
    invoice_id = _settle(runtime)
    runtime["workflow"].submit_payment(invoice_id)
    assert runtime["store"].claim_erp_writeback(invoice_id, lease_seconds=600)  # a worker is mid-write
    held = runtime["store"].get_payment(invoice_id)["erp_claimed_at"]

    def timing_out():
        raise TimeoutError("token endpoint timed out")

    monkeypatch.setattr(runtime["accounting"], "writeback_blocker", timing_out)
    runtime["client"].post(f"/invoices/{invoice_id}/payment/erp-writeback")

    assert runtime["store"].get_payment(invoice_id)["erp_claimed_at"] == held
