"""A permit that expired before it was ever broadcast must not stop every later payment.

New spending waits while any authorization is unresolved. An expired, unused permit was parked as
EXPIRED_NO_RETRY, which counted as unresolved for ever, so one provider outage longer than the
permit lifetime froze the whole queue with no way out. The guard rejects a permit once block time
reaches its expiry, so past expiry plus the margin, an unused permit is provably dead.
"""

from __future__ import annotations

import time
import uuid

from arc_payables import worker
from arc_payables.domain import WorkflowState


def _authorize_during_outage(runtime) -> str:
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    provider = runtime["payment"]
    real = provider.submit_authorized

    def outage(*_args, **_kwargs):
        raise RuntimeError("rpc timeout, nothing broadcast")

    provider.submit_authorized = outage
    runtime["workflow"].submit_payment(invoice_id)
    provider.submit_authorized = real
    assert runtime["store"].get_payment(invoice_id)["confirmation_status"] == "UNCERTAIN"
    return invoice_id


def _set_expiry(runtime, invoice_id: str, expiry: int) -> None:
    payment = runtime["store"].get_payment(invoice_id)
    permit = dict(payment["permit"], expiry=expiry)
    runtime["store"].update_payment(invoice_id, {"permit": permit}, payment["state"], "TEST_SETUP")


def test_an_unused_permit_past_its_margin_is_closed_as_failed(runtime):
    invoice_id = _authorize_during_outage(runtime)
    _set_expiry(runtime, invoice_id, int(time.time()) - runtime["settings"].permit_expiry_margin_seconds - 1)

    worker.run_pass(runtime["workflow"])

    payment = runtime["store"].get_payment(invoice_id)
    assert payment["state"] == WorkflowState.FAILED.value
    assert payment["failure_code"] == "PERMIT_EXPIRED_UNUSED"


def test_inside_the_margin_the_permit_is_still_treated_as_possibly_settling(runtime):
    invoice_id = _authorize_during_outage(runtime)
    _set_expiry(runtime, invoice_id, int(time.time()) - 1)
    calls = runtime["payment"].submission_calls

    runtime["workflow"].submit_payment(invoice_id)

    payment = runtime["store"].get_payment(invoice_id)
    assert payment["state"] == WorkflowState.NEEDS_RECONCILIATION.value
    assert payment["confirmation_status"] == "UNCERTAIN"
    assert runtime["payment"].submission_calls == calls


def _due_today_payable(runtime) -> str:
    from datetime import date, timedelta
    from decimal import Decimal

    from arc_payables import seed
    from arc_payables.domain import InvoiceLine

    payable = seed._erp_payable(
        external_id="PINV-DUE-TODAY",
        invoice_number="ACME-DUE-TODAY",
        amount_units=250 * 10**6,
        invoice_currency="USD",
        invoice_date=date.today() - timedelta(days=20),
        due_date=date.today(),
        lines=(InvoiceLine("INDUSTRIAL-FILTER", "10", 250 * 10**6, "POL-ACME-2026-001-1", ("PRL-ACME-2026-001-1",)),),
        purchase_order_ids=("PO-ACME-2026-001",),
        receipt_ids=("PR-ACME-2026-001",),
        payment_terms="Net 7",
    )
    runtime["store"].seed_fixture("erp_payable", "PINV-DUE-TODAY", payable)
    invoice = seed._local_invoice(payable, Decimal("1"), payee_address=seed.APPROVED_WALLET)
    return runtime["workflow"].create_invoice(invoice, str(uuid.uuid4()))[0].id


def test_closing_an_expired_permit_lets_other_invoices_be_paid(runtime):
    invoice_id = _authorize_during_outage(runtime)
    other = _due_today_payable(runtime)
    _set_expiry(runtime, invoice_id, int(time.time()) - runtime["settings"].permit_expiry_margin_seconds - 1)
    worker.run_pass(runtime["workflow"])

    runtime["workflow"].evaluate(other)
    assert runtime["store"].get_decision(other)["action"] == "PAY_NOW"
    assert runtime["workflow"].submit_payment(other)["payment"]["confirmation_status"] == "CONFIRMED"


def test_a_record_parked_by_the_old_rule_is_closed_on_the_next_pass(runtime):
    invoice_id = _authorize_during_outage(runtime)
    _set_expiry(runtime, invoice_id, int(time.time()) - runtime["settings"].permit_expiry_margin_seconds - 1)
    runtime["store"].update_payment(
        invoice_id, {"confirmation_status": "EXPIRED_NO_RETRY"}, WorkflowState.NEEDS_RECONCILIATION.value, "TEST_SETUP"
    )

    worker.run_pass(runtime["workflow"])

    assert runtime["store"].get_payment(invoice_id)["failure_code"] == "PERMIT_EXPIRED_UNUSED"
