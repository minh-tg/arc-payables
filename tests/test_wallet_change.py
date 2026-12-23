"""A payout wallet that differs from the one this supplier was last paid at needs a person.

Changing bank details is the most common way supplier payments are redirected. The accounting
system's "wallet verified" tick survives an edit of the address beside it, so a swapped wallet was
paid automatically with no alert. The check compares the trusted record with the recipient of this
supplier's most recent settled payment, which this system recorded itself.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

from arc_payables import seed, worker
from arc_payables.domain import InvoiceLine

NEW_WALLET = "0x" + "de" * 20


def _payable(runtime, external_id: str) -> str:
    payable = seed._erp_payable(
        external_id=external_id,
        invoice_number=f"ACME-{external_id}",
        amount_units=250 * 10**6,
        invoice_currency="USD",
        invoice_date=date.today() - timedelta(days=20),
        due_date=date.today(),
        lines=(InvoiceLine("INDUSTRIAL-FILTER", "10", 250 * 10**6, "POL-ACME-2026-001-1", ("PRL-ACME-2026-001-1",)),),
        purchase_order_ids=("PO-ACME-2026-001",),
        receipt_ids=("PR-ACME-2026-001",),
        payment_terms="Net 7",
    )
    runtime["store"].seed_fixture("erp_payable", external_id, payable)
    invoice = seed._local_invoice(payable, Decimal("1"), payee_address=None)
    return runtime["workflow"].create_invoice(invoice, str(uuid.uuid4()))[0].id


def _swap_wallet(runtime, invoice_id: str) -> None:
    supplier_id = runtime["store"].get_invoice(invoice_id).supplier_id
    supplier = runtime["store"].get_fixture("supplier", supplier_id)
    runtime["store"].seed_fixture("supplier", supplier_id, {**supplier, "approved_wallet": NEW_WALLET})
    runtime["store"].seed_fixture("screening", NEW_WALLET, {"status": "CLEAR"})


def _failing(decision: dict) -> list[str]:
    return [check["code"] for check in decision["policy_checks"] if not check["passed"]]


def test_a_swapped_wallet_is_held_for_a_person_and_autopay_does_not_pay_it(runtime):
    first = _payable(runtime, "PINV-FIRST")
    runtime["workflow"].evaluate(first)
    runtime["workflow"].submit_payment(first)
    second = _payable(runtime, "PINV-SECOND")
    _swap_wallet(runtime, second)

    decision = runtime["workflow"].evaluate(second)["decision"]
    assert decision["action"] == "ESCALATE"
    assert _failing(decision) == ["supplier_wallet_changed"]

    worker.run_pass(runtime["workflow"], autopay=True)
    assert runtime["store"].get_payment(second) is None


def test_a_reviewer_can_confirm_the_new_wallet(runtime):
    first = _payable(runtime, "PINV-FIRST")
    runtime["workflow"].evaluate(first)
    runtime["workflow"].submit_payment(first)
    second = _payable(runtime, "PINV-SECOND")
    _swap_wallet(runtime, second)
    runtime["workflow"].evaluate(second)

    approved = runtime["workflow"].approve(
        second,
        {
            "reviewer": "controller",
            "approved": True,
            "note": "Confirmed by phone on the number we hold",
            "acknowledged_checks": ["supplier_wallet_changed"],
        },
    )

    assert approved["decision"]["action"] == "PAY_NOW"
    payment = runtime["workflow"].submit_payment(second)
    assert runtime["store"].get_payment(second)["permit"]["recipient"] == NEW_WALLET
    assert payment["payment"]["confirmation_status"] == "CONFIRMED"


def test_a_supplier_never_paid_before_is_not_flagged(runtime):
    first = _payable(runtime, "PINV-FIRST")
    decision = runtime["workflow"].evaluate(first)["decision"]
    assert "supplier_wallet_changed" not in [check["code"] for check in decision["policy_checks"]]


def test_going_back_to_a_wallet_used_earlier_the_same_day_is_held(runtime):
    workflow, store = runtime["workflow"], runtime["store"]
    first = _payable(runtime, "PINV-FIRST")
    supplier_id = store.get_invoice(first).supplier_id
    original = store.get_fixture("supplier", supplier_id)
    workflow.evaluate(first)
    workflow.submit_payment(first)
    second = _payable(runtime, "PINV-SECOND")
    _swap_wallet(runtime, second)
    workflow.evaluate(second)
    review = {
        "reviewer": "R",
        "approved": True,
        "note": "Confirmed",
        "acknowledged_checks": ["supplier_wallet_changed"],
    }
    workflow.approve(second, review)
    workflow.submit_payment(second)
    assert store.get_payment(second)["permit"]["recipient"] == NEW_WALLET
    third = _payable(runtime, "PINV-THIRD")
    assert _failing(workflow.evaluate(third)["decision"]) == [], "the wallet paid last"

    store.seed_fixture("supplier", supplier_id, original)

    assert _failing(workflow.evaluate(third)["decision"]) == ["supplier_wallet_changed"]


def test_the_same_wallet_as_last_time_passes(runtime):
    first = _payable(runtime, "PINV-FIRST")
    runtime["workflow"].evaluate(first)
    runtime["workflow"].submit_payment(first)
    second = _payable(runtime, "PINV-SECOND")

    decision = runtime["workflow"].evaluate(second)["decision"]
    check = next(check for check in decision["policy_checks"] if check["code"] == "supplier_wallet_changed")
    assert check["passed"] is True
    assert decision["action"] == "PAY_NOW"
