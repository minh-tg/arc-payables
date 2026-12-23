"""A payout wallet that differs from the one this supplier was last paid at needs a person.

Changing bank details is the most common way supplier payments are redirected. The accounting
system's "wallet verified" tick survives an edit of the address beside it, so a swapped wallet was
paid automatically with no alert. The check compares the trusted record with the recipient of this
supplier's most recent settled payment, which this system recorded itself.
"""

from __future__ import annotations

import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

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


@pytest.mark.parametrize("first_is_confirmed", ["on time", "late", "a day late"])
def test_the_wallet_paid_last_is_the_one_authorized_last(runtime, first_is_confirmed):
    """A confirmation found late is recorded late, so the settlement time does not say which came last."""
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
    # The two are authorized within a second here, so the first is moved a minute back.
    earlier, later = store.get_payment(first), store.get_payment(second)
    # Its permit expires later all the same, as it does after PERMIT_LIFETIME_SECONDS was lowered.
    authorized = datetime.fromisoformat(later["authorized_at"]) - timedelta(minutes=1)
    permit = {**earlier["permit"], "expiry": later["permit"]["expiry"] + 60}
    changes = {"permit": permit, "authorized_at": authorized.isoformat()}
    if first_is_confirmed != "on time":
        settled = datetime.fromisoformat(later["settled_at"])
        if first_is_confirmed == "late":
            changes["settled_at"] = (settled + timedelta(microseconds=1)).isoformat()
        else:
            later_changes = {"settled_at": (settled - timedelta(days=1)).isoformat()}
            store.update_payment(second, later_changes, later["state"], "TEST_SETUP")
    store.update_payment(first, changes, earlier["state"], "TEST_SETUP")
    third = _payable(runtime, "PINV-THIRD")

    assert _failing(workflow.evaluate(third)["decision"]) == []

    store.seed_fixture("supplier", supplier_id, original)
    assert _failing(workflow.evaluate(third)["decision"]) == ["supplier_wallet_changed"]


@pytest.mark.parametrize("wallet", ["the first", "the second"])
def test_two_wallets_paid_before_the_order_was_stored_need_a_person(runtime, wallet):
    workflow, store = runtime["workflow"], runtime["store"]
    supplier_id = store.get_invoice(runtime["legitimate_id"]).supplier_id
    original = store.get_fixture("supplier", supplier_id)
    older, review = _pay_two_wallets(runtime)
    _forget_the_order(runtime, older)
    if wallet == "the first":
        store.seed_fixture("supplier", supplier_id, original)
    third = _payable(runtime, "PINV-THIRD")

    decision = workflow.evaluate(third)["decision"]

    assert _failing(decision) == ["supplier_wallet_changed"]
    (check,) = [check for check in decision["policy_checks"] if check["code"] == "supplier_wallet_changed"]
    assert "more than one wallet, and which" in check["detail"]
    assert workflow.approve(third, review)["state"] == "ELIGIBLE"


def test_a_payment_held_by_the_upgrade_closes_and_its_invoice_goes_to_a_reviewer(runtime, monkeypatch):
    """Nobody can review a wallet while a payment to it is live, so the hold has to end by itself."""
    workflow, store = runtime["workflow"], runtime["store"]
    older, review = _pay_two_wallets(runtime)
    live = _payable(runtime, "PINV-LIVE")
    assert workflow.evaluate(live)["state"] == "ELIGIBLE"

    def outage(*_args, **_kwargs):
        raise RuntimeError("nothing broadcast")

    with monkeypatch.context() as patched:
        patched.setattr(runtime["payment"], "submit_authorized", outage)
        workflow.submit_payment(live)
    _forget_the_order(runtime, older)

    workflow.submit_payment(live)
    held = store.get_payment(live)
    assert held["withheld_reason"] == "WITHHELD_CHECKS_FAILED"

    expired = int(time.time()) - runtime["settings"].permit_expiry_margin_seconds - 1
    store.update_payment(live, {"permit": {**held["permit"], "expiry": expired}}, held["state"], "TEST_SETUP")
    worker.run_pass(workflow)

    assert store.get_payment(live)["state"] == "FAILED"
    assert workflow.get_invoice(live)["state"] == "ESCALATED"
    assert workflow.approve(live, review)["state"] == "ELIGIBLE"
    assert workflow.submit_payment(live)["payment"]["confirmation_status"] == "CONFIRMED"


def _pay_two_wallets(runtime) -> tuple[tuple[str, str], dict]:
    """Two settled payments, the second to a new wallet a reviewer accepted, and that review."""
    workflow = runtime["workflow"]
    first = _payable(runtime, "PINV-FIRST")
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
    return (first, second), review


def _forget_the_order(runtime, invoice_ids) -> None:
    """Leave these payments as the version before stored them."""
    store = runtime["store"]
    for paid in invoice_ids:
        store.update_payment(paid, {"authorized_at": None}, store.get_payment(paid)["state"], "TEST_SETUP")


def test_a_payment_without_an_authorization_time_is_older_than_one_that_has_it(runtime):
    from arc_payables.domain import InvoiceHistory, SettledPayment
    from arc_payables.policy import _last_paid_wallets

    today = date.today()
    # A was paid first, but its confirmation was found days later, so its settlement day is the later one.
    before = [SettledPayment("a", "S", 1, today, "0xA"), SettledPayment("b", "S", 1, today - timedelta(days=9), "0xB")]
    assert _last_paid_wallets(InvoiceHistory((), tuple(before)), "S") == {"0xa", "0xb"}
    since = SettledPayment("c", "S", 1, today - timedelta(days=1), "0xC", datetime.now().astimezone())
    assert _last_paid_wallets(InvoiceHistory((), (*before, since)), "S") == {"0xc"}


def test_the_same_wallet_as_last_time_passes(runtime):
    first = _payable(runtime, "PINV-FIRST")
    runtime["workflow"].evaluate(first)
    runtime["workflow"].submit_payment(first)
    second = _payable(runtime, "PINV-SECOND")

    decision = runtime["workflow"].evaluate(second)["decision"]
    check = next(check for check in decision["policy_checks"] if check["code"] == "supplier_wallet_changed")
    assert check["passed"] is True
    assert decision["action"] == "PAY_NOW"
