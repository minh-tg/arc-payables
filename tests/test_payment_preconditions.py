"""What has to be true before a payment is authorized, retried, closed or written to the ledger."""

from __future__ import annotations

import time

import pytest
from test_expired_permit import _authorize_during_outage
from test_payment_retry import _fail_first_attempt
from test_workflow import _new_invoice

from arc_payables.seed import SUPPLIER_ID
from arc_payables.service import WorkflowError


def _refused(runtime, invoice_id: str) -> tuple[int, str]:
    with pytest.raises(WorkflowError) as refused:
        runtime["workflow"].submit_payment(invoice_id)
    assert runtime["store"].get_payment(invoice_id) is None
    assert runtime["payment"].submission_calls == 0
    return refused.value.status_code, refused.value.code


def test_an_invoice_nobody_evaluated_cannot_be_paid(runtime):
    assert _refused(runtime, runtime["legitimate_id"]) == (409, "evaluation_required")


def test_a_waiting_invoice_is_not_paid_because_it_became_payable_since(runtime):
    """The recorded decision says wait. A person sees the new one before money moves."""
    from datetime import date, timedelta

    invoice = _new_invoice(runtime, due_date=date.today() + timedelta(days=20), discount_percent=None)
    assert runtime["workflow"].evaluate(invoice.id)["state"] == "WAITING"
    runtime["settings"].payment_due_window_days = 40

    assert _refused(runtime, invoice.id) == (409, "payment_not_eligible")

    assert runtime["workflow"].evaluate(invoice.id)["state"] == "ELIGIBLE"


@pytest.fixture
def wrongly_payable(runtime, monkeypatch):
    """A policy that keeps answering "pay", so only the last checks before the permit are left."""
    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    decide, answers = workflow._decide, []

    def first(*args, **kwargs):
        answers.append(decide(*args, **kwargs))
        return answers[-1]

    monkeypatch.setattr(workflow, "_decide", first)
    assert workflow.evaluate(invoice_id)["state"] == "ELIGIBLE"
    monkeypatch.setattr(workflow, "_decide", lambda *_args, **_kwargs: answers[-1])
    return invoice_id


def test_no_permit_without_a_wallet_in_the_supplier_record(runtime, wrongly_payable):
    supplier = runtime["store"].get_supplier_fixture(SUPPLIER_ID)
    runtime["store"].seed_fixture("supplier", SUPPLIER_ID, {**supplier, "approved_wallet": None})
    assert _refused(runtime, wrongly_payable) == (409, "trusted_payee_missing")


def test_no_permit_without_a_known_amount(runtime, wrongly_payable, monkeypatch):
    converter = runtime["workflow"].policy.converter
    monkeypatch.setattr(converter, "settlement_amount_usdc", lambda *_args: None)
    assert _refused(runtime, wrongly_payable) == (409, "unsupported_settlement_currency")


@pytest.mark.parametrize("missing", ["wallet_address", "guard_address"])
def test_no_permit_without_a_paying_wallet_and_a_contract(runtime, wrongly_payable, monkeypatch, missing):
    monkeypatch.setattr(runtime["payment"], missing, None)
    assert _refused(runtime, wrongly_payable) == (503, "payment_provider_not_configured")


def test_only_a_confirmed_payment_is_written_to_the_ledger(runtime):
    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    with pytest.raises(WorkflowError) as unpaid:
        workflow.retry_erp_writeback(invoice_id)
    assert unpaid.value.code == "settlement_not_confirmed"

    _authorize_during_outage(runtime)
    with pytest.raises(WorkflowError) as unconfirmed:
        workflow.retry_erp_writeback(invoice_id)
    assert unconfirmed.value.code == "settlement_not_confirmed"
    assert runtime["accounting"].entries == {}


def test_a_ledger_entry_without_a_fee_is_complete_and_not_written_again(runtime, monkeypatch):
    workflow, store, invoice_id = runtime["workflow"], runtime["store"], runtime["legitimate_id"]
    workflow.evaluate(invoice_id)
    workflow.submit_payment(invoice_id)
    store.update_payment(invoice_id, {"fee_units": 0, "erp_fee_status": None}, "ERP_PENDING", "TEST_SETUP")

    def write(*_args, **_kwargs):
        raise AssertionError("the payment is already in the ledger and has no fee")

    monkeypatch.setattr(store, "claim_erp_writeback", write)
    assert workflow.retry_erp_writeback(invoice_id)["state"] == "ERP_RECORDED"


def _at(monkeypatch, moment: int) -> None:
    monkeypatch.setattr(time, "time", lambda: float(moment))


def test_a_failed_payment_can_be_replaced_from_the_end_of_the_margin(runtime, monkeypatch):
    workflow, invoice_id = runtime["workflow"], _fail_first_attempt(runtime)
    invoice, failed = runtime["store"].get_invoice(invoice_id), runtime["store"].get_payment(invoice_id)
    clear_at = failed["permit"]["expiry"] + runtime["settings"].permit_expiry_margin_seconds

    _at(monkeypatch, clear_at - 1)
    with pytest.raises(WorkflowError) as early:
        workflow._check_failed_attempt_is_dead(invoice, failed)
    assert early.value.code == "failed_permit_still_valid"

    _at(monkeypatch, clear_at)
    assert workflow._check_failed_attempt_is_dead(invoice, failed) is None


def test_an_unused_permit_is_not_sent_from_its_expiry_and_closed_after_the_margin(runtime, monkeypatch):
    workflow, store, invoice_id = runtime["workflow"], runtime["store"], _authorize_during_outage(runtime)
    expiry = store.get_payment(invoice_id)["permit"]["expiry"]
    margin = runtime["settings"].permit_expiry_margin_seconds

    def send(*_args, **_kwargs):
        raise AssertionError("an expired permit must not be sent")

    monkeypatch.setattr(runtime["payment"], "submit_authorized", send)
    for moment, state, reason in (
        (expiry, "NEEDS_RECONCILIATION", "PERMIT_EXPIRY_MARGIN"),
        (expiry + margin - 1, "NEEDS_RECONCILIATION", "PERMIT_EXPIRY_MARGIN"),
        (expiry + margin, "FAILED", "PERMIT_EXPIRED_UNUSED"),
    ):
        _at(monkeypatch, moment)
        workflow.reconcile_payment(invoice_id)
        payment = store.get_payment(invoice_id)
        assert (payment["state"], payment["failure_code"]) == (state, reason), moment - expiry
