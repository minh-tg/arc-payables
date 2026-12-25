"""Many small invoices must not add up to more than a reviewer would have wanted to see."""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from test_approval_binding import _approve
from test_second_approver import _review

from arc_payables import seed, worker
from arc_payables.api import create_app
from arc_payables.domain import InvoiceLine, utcnow
from arc_payables.service import WorkflowError
from arc_payables.settings import Settings


def _flow(tmp_path, **limits):
    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "db.sqlite3",
        min_reserve_usdc=Decimal(0),
        # These tests are about sums. Five equal orders to one supplier would otherwise need a reviewer as outliers.
        risk_amount_outlier_multiple=Decimal(1000),
        **limits,
    )
    flow = create_app(settings=settings).state.workflow
    seed.seed_demo(flow.store)
    return flow


def _bill(flow, tag, amount, due_in_days=0):
    """A bill with an order and a receipt of its own over the same amount, so every check can pass."""

    def swap(text):
        for prefix in ("PO", "PR", "POL", "PRL"):
            text = text.replace(f'"{prefix}-ACME-2026-001', f'"{prefix}-{tag}')
        return text.replace("250000000", str(amount * 10**6))

    for kind, key in (("purchase_order", "PO"), ("receipt", "PR")):
        record = flow.store.get_fixture(kind, f"{key}-ACME-2026-001")
        flow.store.seed_fixture(kind, f"{key}-{tag}", json.loads(swap(json.dumps(record))))
    payable = seed._erp_payable(
        external_id=tag,
        invoice_number=f"INV-{tag}",
        amount_units=amount * 10**6,
        invoice_currency="USD",
        invoice_date=date.today() - timedelta(days=20),
        due_date=date.today() + timedelta(days=due_in_days),
        lines=(InvoiceLine("INDUSTRIAL-FILTER", "10", amount * 10**6, f"POL-{tag}-1", (f"PRL-{tag}-1",)),),
        purchase_order_ids=(f"PO-{tag}",),
        receipt_ids=(f"PR-{tag}",),
        payment_terms="Net 7",
    )
    flow.store.seed_fixture("erp_payable", tag, payable)
    invoice = seed._local_invoice(payable, Decimal(1), payee_address=seed.APPROVED_WALLET)
    return flow.create_invoice(invoice, str(uuid.uuid4()))[0].id


def _failed(flow, invoice_id):
    return {c["code"] for c in flow.store.get_decision(invoice_id)["policy_checks"] if not c["passed"]}


def _paid(flow, ids):
    return [flow.store.get_invoice(i).amount_units // 10**6 for i in ids if flow.store.get_payment(i)]


def _change_payment(flow, invoice_id, **updates):
    flow.store.update_payment(invoice_id, updates, flow.store.get_payment(invoice_id)["state"], "TEST_SETUP")


def test_a_bill_split_into_five_is_paid_once_and_then_needs_a_reviewer(tmp_path):
    """The audit's case, with the settings a new deployment starts with. It used to pay all 2,250."""
    flow = _flow(tmp_path)
    ids = [_bill(flow, f"SPLIT-{amount}", amount) for amount in (950, 400, 350, 300, 250)]
    for invoice_id in ids:
        assert flow.evaluate(invoice_id)["decision"]["action"] == "PAY_NOW"

    worker.run_pass(flow, autopay=True)

    paid = _paid(flow, ids)
    assert len(paid) >= 1 and sum(paid) <= 1000
    for invoice_id in ids:
        if not flow.store.get_payment(invoice_id):
            assert flow.store.get_state(invoice_id) == "ESCALATED"
            assert _failed(flow, invoice_id) == {"supplier_week_limit"}


def test_a_payment_that_goes_over_the_limit_meanwhile_is_refused_at_the_last_check(tmp_path):
    flow = _flow(tmp_path)
    first, second = _bill(flow, "A", 600), _bill(flow, "B", 500)
    flow.evaluate(first), flow.evaluate(second)
    flow.submit_payment(first)
    with pytest.raises(WorkflowError):
        flow.submit_payment(second)
    assert flow.store.get_payment(second) is None
    assert _failed(flow, second) == {"supplier_week_limit"}


@pytest.mark.parametrize(("second", "asks"), [(400, False), (401, True)])
def test_the_limit_itself_is_still_allowed(tmp_path, second, asks):
    flow = _flow(tmp_path)
    first, other = _bill(flow, "A", 600), _bill(flow, "B", second)
    flow.evaluate(first), flow.submit_payment(first)
    flow.evaluate(other)
    assert _failed(flow, other) == ({"supplier_week_limit"} if asks else set())


@pytest.mark.parametrize(("days", "asks"), [(6.9, True), (7.1, False)])
def test_a_payment_counts_for_seven_days(tmp_path, days, asks):
    flow = _flow(tmp_path)
    first, other = _bill(flow, "A", 600), _bill(flow, "B", 500)
    flow.evaluate(first), flow.submit_payment(first)
    _change_payment(flow, first, authorized_at=(utcnow() - timedelta(days=days)).isoformat())
    flow.evaluate(other)
    assert ("supplier_week_limit" in _failed(flow, other)) is asks


def test_a_payment_with_an_unclear_result_counts_and_a_failed_one_does_not(tmp_path):
    flow = _flow(tmp_path)
    first, other = _bill(flow, "A", 600), _bill(flow, "B", 500)
    flow.evaluate(first), flow.submit_payment(first)
    flow.store.update_payment(first, {"confirmation_status": "UNCERTAIN"}, "NEEDS_RECONCILIATION", "TEST_SETUP")
    flow.evaluate(other)
    assert "supplier_week_limit" in _failed(flow, other)
    flow.store.update_payment(first, {"confirmation_status": "FAILED"}, "FAILED", "TEST_SETUP")
    flow.evaluate(other)
    assert "supplier_week_limit" not in _failed(flow, other)


def test_a_second_supplier_record_with_the_same_wallet_counts_together(tmp_path):
    flow = _flow(tmp_path)
    first, other = _bill(flow, "A", 600), _bill(flow, "B", 500)
    flow.evaluate(first), flow.submit_payment(first)
    with flow.store._connect() as connection:
        connection.execute(
            "UPDATE invoices SET data_json=json_set(data_json,'$.supplier_id','SUP-OTHER') WHERE id=?", (first,)
        )
    flow.evaluate(other)
    assert "supplier_week_limit" in _failed(flow, other)


def test_what_a_reviewer_accepted_does_not_use_up_the_limit(tmp_path):
    flow = _flow(tmp_path)
    large, small = _bill(flow, "LARGE", 1500), _bill(flow, "SMALL", 900)
    assert _approve(flow, large) == ["amount_limit"]
    flow.submit_payment(large)
    assert flow.store.get_payment(large)["reviewed"] is True
    assert flow.evaluate(small)["decision"]["action"] == "PAY_NOW"
    flow.submit_payment(small)
    assert flow.store.get_payment(small)["reviewed"] is False


def test_a_reviewer_can_accept_going_over_the_limit(tmp_path):
    flow = _flow(tmp_path)
    first, other = _bill(flow, "A", 600), _bill(flow, "B", 500)
    flow.evaluate(first), flow.submit_payment(first)
    assert _approve(flow, other) == ["supplier_week_limit"]
    assert flow.submit_payment(other)["state"] == "ERP_RECORDED"


def test_the_day_limit_counts_every_supplier(tmp_path):
    flow = _flow(tmp_path, max_supplier_week_usdc=Decimal(100_000), max_day_usdc=Decimal(1000))
    first, other = _bill(flow, "A", 600), _bill(flow, "B", 500)
    flow.evaluate(first), flow.submit_payment(first)
    with flow.store._connect() as connection:
        connection.execute(
            "UPDATE invoices SET data_json=json_set(data_json,'$.supplier_id','SUP-OTHER') WHERE id=?", (first,)
        )
    flow.evaluate(other)
    assert _failed(flow, other) == {"day_limit"}
    _change_payment(flow, first, authorized_at=(utcnow() - timedelta(hours=25)).isoformat())
    flow.evaluate(other)
    assert _failed(flow, other) == set()


def test_splitting_does_not_get_around_the_second_approver(tmp_path):
    """Two bills of 700 with a rule from 1,000 on. Each was below it, together they are not."""
    flow = _flow(tmp_path, max_invoice_usdc=Decimal(500), second_approver_from_usdc=Decimal(1000))
    first, other = _bill(flow, "A", 700), _bill(flow, "B", 700)
    _approve(flow, first)
    flow.submit_payment(first)

    review = flow.evaluate(other)["next_actions"][0]
    assert review["approvals_needed"] == 2
    assert _review(flow, other, "Dana")["state"] == "ESCALATED"
    assert flow.get_invoice(other)["next_actions"][0]["approved_by"] == ["Dana"]
    assert _review(flow, other, "Kim")["decision"]["action"] == "PAY_NOW"
    assert flow.submit_payment(other)["state"] == "ERP_RECORDED"


def test_a_payment_already_authorized_is_not_held_back_by_its_own_limit(tmp_path, monkeypatch):
    """The limit was settled when it was authorized. Lowering it later must not leave the payment stuck."""
    flow = _flow(tmp_path)
    invoice_id = _bill(flow, "A", 900)
    flow.evaluate(invoice_id)
    provider = flow.payment_provider
    submit = provider.submit_authorized

    def lost(*args, **kwargs):
        raise ConnectionError("no answer")

    monkeypatch.setattr(provider, "submit_authorized", lost)
    flow.submit_payment(invoice_id)
    monkeypatch.setattr(provider, "submit_authorized", submit)
    flow.settings.max_supplier_week_usdc = Decimal(100)
    flow.settings.max_day_usdc = Decimal(100)
    assert flow.reconcile_payment(invoice_id)["state"] == "ERP_RECORDED"


def test_an_unclear_screening_lowers_the_weekly_limit_too(tmp_path):
    flow = _flow(tmp_path, screening_medium_tier_handling="limit")
    first, other = _bill(flow, "A", 200), _bill(flow, "B", 100)
    flow.store.seed_fixture("screening", seed.APPROVED_WALLET.lower(), {"status": "INCONCLUSIVE"})
    flow.evaluate(first), flow.submit_payment(first)
    flow.evaluate(other)
    assert _failed(flow, other) == {"supplier_week_limit"}
    assert "250 USDC." in next(
        c["detail"] for c in flow.store.get_decision(other)["policy_checks"] if c["code"] == "supplier_week_limit"
    )


def test_empty_settings_follow_the_limit_per_invoice(monkeypatch):
    monkeypatch.setenv("MAX_SUPPLIER_WEEK_USDC", "")
    monkeypatch.setenv("MAX_DAY_USDC", "")
    settings = Settings(_env_file=None, max_invoice_usdc=Decimal(300))
    assert (settings.max_supplier_week_units, settings.max_day_units) == (300 * 10**6, 1500 * 10**6)
    monkeypatch.setenv("MAX_SUPPLIER_WEEK_USDC", "0")
    assert Settings(_env_file=None).max_supplier_week_units == 0


def test_a_bill_that_is_not_due_yet_waits_for_its_date_and_not_for_a_reviewer(tmp_path):
    flow = _flow(tmp_path)
    first, later = _bill(flow, "A", 600), _bill(flow, "B", 500, due_in_days=30)
    flow.evaluate(first), flow.submit_payment(first)
    assert flow.evaluate(later)["decision"]["action"] == "WAIT"
    assert _failed(flow, later) <= {"payment_timing"}


@pytest.mark.parametrize("change", ["time passed", "higher limit"])
def test_a_bill_stopped_by_the_limit_goes_on_by_itself_once_there_is_room(tmp_path, change):
    flow = _flow(tmp_path)
    first, other = _bill(flow, "A", 600), _bill(flow, "B", 500)
    flow.evaluate(first), flow.submit_payment(first)
    flow.evaluate(other)
    assert flow.store.get_state(other) == "ESCALATED"

    events = len(flow.store.events(other))
    worker.run_pass(flow, autopay=True)
    assert flow.store.get_payment(other) is None
    worker.run_pass(flow, autopay=True)
    assert len(flow.store.events(other)) == events, "a pass without news writes nothing"

    if change == "time passed":
        _change_payment(flow, first, authorized_at=(utcnow() - timedelta(days=8)).isoformat())
    else:
        flow.settings.max_supplier_week_usdc = Decimal(2000)
    worker.run_pass(flow, autopay=True)
    assert flow.store.get_payment(other)["confirmation_status"] == "CONFIRMED"


def test_a_lost_payment_is_held_when_an_unclear_screening_lowers_the_limit(tmp_path, monkeypatch):
    flow = _flow(tmp_path, screening_medium_tier_handling="limit")
    first, other = _bill(flow, "A", 700), _bill(flow, "B", 200)
    flow.evaluate(first), flow.submit_payment(first)
    flow.evaluate(other)

    def lost(*args, **kwargs):
        raise ConnectionError("no answer")

    with monkeypatch.context() as patch:
        patch.setattr(flow.payment_provider, "submit_authorized", lost)
        flow.submit_payment(other)
    flow.store.seed_fixture("screening", seed.APPROVED_WALLET.lower(), {"status": "INCONCLUSIVE"})
    flow.reconcile_payment(other)
    held = flow.store.get_payment(other)
    assert (held["withheld_reason"], held["confirmation_status"]) == ("WITHHELD_SCREENING", "UNCERTAIN")


def test_payments_from_before_the_update_keep_their_reviewer(tmp_path):
    """The first start after the update must not count an accepted payment as one nobody looked at."""
    flow = _flow(tmp_path)
    large, small = _bill(flow, "LARGE", 6000), _bill(flow, "SMALL", 300)
    _approve(flow, large)
    flow.submit_payment(large)
    flow.evaluate(small), flow.submit_payment(small)
    with flow.store._connect() as connection:
        connection.execute("UPDATE payments SET record_json=json_remove(record_json,'$.reviewed')")
        connection.execute("DELETE FROM schema_migrations WHERE version LIKE '015%'")
    flow.store.initialize()
    assert flow.store.get_payment(large).get("reviewed") is True
    assert not flow.store.get_payment(small).get("reviewed")
    other = _bill(flow, "OTHER", 700)
    assert flow.evaluate(other)["decision"]["action"] == "PAY_NOW"
