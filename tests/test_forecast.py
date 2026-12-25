"""Forward coverage: does the treasury cover what is actually coming?

These reuse the plan's test helpers on purpose: the forecast and the payment plan must not
disagree about what is affordable, so they share one reserve-floor rule and one set of
fixtures.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal

from test_prioritisation import _add_invoice, _workspace

from arc_payables.attention import build_attention
from arc_payables.currency import MultiCurrencyConverter
from arc_payables.domain import USDC_SCALE
from arc_payables.forecast import build_forecast
from arc_payables.monitoring import supplier_risk_overview
from arc_payables.prioritisation import PaymentPrioritiser
from arc_payables.settings import Settings


def _settle_seed(store):
    """Park the seeded demo invoices so a forecast covers only this test's obligations.

    The seed data is real (and the suspicious invoice is genuinely owed), so a test that wants
    to reason about a specific set of obligations has to retire it first rather than pretend it
    is not there.
    """
    for invoice, _state in store.list_invoices():
        if invoice.id.startswith("demo-invoice"):
            store.set_state(invoice.id, "ERP_RECORDED", "TEST_SETTLED", {"reason": "test isolation"})


def test_obligations_are_ordered_by_due_date_with_reasons(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=10_000 * USDC_SCALE, reserve=Decimal("0"))
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=5, number="FC-LATER")
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=-3, number="FC-OVERDUE")
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=0, number="FC-TODAY")

    forecast = build_forecast(workflow, days=30)

    numbers = [item.invoice_number for item in forecast.obligations]
    assert numbers.index("FC-OVERDUE") < numbers.index("FC-TODAY") < numbers.index("FC-LATER")
    overdue = next(item for item in forecast.obligations if item.invoice_number == "FC-OVERDUE")
    assert "overdue" in overdue.reasons and overdue.days_until_due < 0
    assert forecast.shortfall is False


def test_the_shortfall_date_is_the_first_obligation_the_balance_cannot_cover(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=300 * USDC_SCALE, reserve=Decimal("0"))
    _settle_seed(store)
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=1, number="FC-FIRST")
    _add_invoice(workflow, store, amount=250 * USDC_SCALE, due_in_days=6, number="FC-SECOND")

    forecast = build_forecast(workflow, days=30)

    assert forecast.shortfall is True
    assert forecast.shortfall_date == date.today() + timedelta(days=6)
    assert "FC-SECOND" in [item.invoice_number for item in forecast.obligations if not item.coverable]
    covered = next(item for item in forecast.obligations if item.invoice_number == "FC-FIRST")
    assert covered.coverable is True
    assert covered.projected_balance_units == 200 * USDC_SCALE
    uncovered = next(item for item in forecast.obligations if item.invoice_number == "FC-SECOND")
    assert uncovered.projected_balance_units is None
    assert Decimal(forecast.to_dict()["shortfall_usdc"]) == Decimal("250")


def _in_currency(store, invoice_id, currency):
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "UPDATE invoices SET data_json=json_set(data_json,'$.currency',?) WHERE id=?", (currency, invoice_id)
        )


def test_an_invoice_without_an_exchange_rate_is_listed_but_in_no_total(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=300 * USDC_SCALE, reserve=Decimal("0"))
    _settle_seed(store)
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=1, number="FC-USDC")
    euros = _add_invoice(workflow, store, amount=9_000 * USDC_SCALE, due_in_days=0, number="FC-EUR")
    later = _add_invoice(workflow, store, amount=7 * USDC_SCALE, due_in_days=90, number="FC-EUR-LATER")
    for invoice in (euros, later):
        _in_currency(store, invoice.id, "EUR")

    forecast = build_forecast(workflow, days=30).to_dict()

    assert (forecast["due_within_horizon_usdc"], forecast["coverable_usdc"]) == ("100", "100")
    assert forecast["shortfall"] is False and forecast["beyond_horizon_usdc"] == "0"
    assert set(forecast["not_counted_invoice_ids"]) == {euros.id, later.id}
    note = next(note for note in forecast["notes"] if "exchange rate" in note)
    assert "EUR" in note and "FC-EUR" in note and "FC-EUR-LATER" in note
    row = next(item for item in forecast["obligations"] if item["invoice_id"] == euros.id)
    assert (row["amount"], row["currency"], row["amount_usdc"], row["coverable"]) == ("9000", "EUR", None, None)

    plan = next(
        item for item in PaymentPrioritiser(workflow).plan().to_dict()["excluded"] if item["invoice_id"] == euros.id
    )
    assert (plan["amount"], plan["currency"], plan["amount_usdc"]) == ("9000", "EUR", None)
    supplier = supplier_risk_overview(workflow)
    assert sum(item["open_not_counted"] for item in supplier) == 2
    assert sum(Decimal(item["open_amount_usdc"]) for item in supplier) == 100


def test_a_discount_without_an_exchange_rate_still_has_its_deadline(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=300 * USDC_SCALE, reserve=Decimal("0"))
    _settle_seed(store)
    euros = _add_invoice(
        workflow,
        store,
        amount=9_000 * USDC_SCALE,
        due_in_days=5,
        number="FC-EUR",
        discount_percent="2.00",
        discount_in_days=1,
    )
    _in_currency(store, euros.id, "EUR")

    forecast = build_forecast(workflow, days=30).to_dict()

    row = next(item for item in forecast["obligations"] if item["invoice_id"] == euros.id)
    assert (row["discount_value_usdc"], row["discount_percent"]) == (None, "2.00")
    assert row["discount_deadline"] == (date.today() + timedelta(days=1)).isoformat()
    assert "early_payment_discount_expiring" in row["reasons"]
    assert not any("No discounts" in note for note in forecast["notes"])


def test_the_attention_total_says_how_many_invoices_it_leaves_out(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=300 * USDC_SCALE, reserve=Decimal("0"))
    _settle_seed(store)
    held = [
        _add_invoice(workflow, store, amount=units * USDC_SCALE, due_in_days=1, number=number)
        for units, number in ((100, "FC-USDC"), (9_000, "FC-EUR"))
    ]
    _in_currency(store, held[1].id, "EUR")
    for invoice in held:
        store.set_state(invoice.id, "HELD", "TEST_STATE_SET")

    item = next(entry for entry in build_attention(workflow)["items"] if entry["code"] == "invoice_held")

    assert (item["count"], item["detail"]["total_usdc"], item["detail"]["not_counted"]) == (2, "100", 1)


def test_an_exchange_rate_decides_what_is_due_and_what_the_balance_covers(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=300 * USDC_SCALE, reserve=Decimal("0"))
    _settle_seed(store)
    euros = _add_invoice(workflow, store, amount=200 * USDC_SCALE, due_in_days=0, number="FC-EUR")
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=1, number="FC-USDC")
    _in_currency(store, euros.id, "EUR")
    workflow.policy.converter = MultiCurrencyConverter(rates={"EUR": Decimal("1.1")})

    forecast = build_forecast(workflow, days=30)

    assert forecast.due_total_units == 320 * USDC_SCALE
    assert [(item.invoice_number, item.coverable) for item in forecast.obligations] == [
        ("FC-EUR", True),
        ("FC-USDC", False),
    ]
    assert forecast.shortfall_units == 100 * USDC_SCALE
    assert not forecast.not_counted


def test_the_reserve_floor_is_respected_exactly_as_the_plan_does(tmp_path):
    """A balance that covers the same set of invoices under both rules."""
    _, store, workflow, _ = _workspace(tmp_path, balance_units=1_000 * USDC_SCALE, reserve=Decimal("300"))
    _settle_seed(store)
    _add_invoice(workflow, store, amount=700 * USDC_SCALE, due_in_days=0, number="FC-BIG")
    _add_invoice(workflow, store, amount=700 * USDC_SCALE, due_in_days=1, number="FC-BIG2")

    forecast = build_forecast(workflow, days=30)

    # 1000 - 700 = 300, which is the floor, so the first is covered and the second is not.
    assert forecast.obligations[0].invoice_number in {"FC-BIG", "FC-BIG2"}
    assert sum(1 for item in forecast.obligations if item.coverable) == 1
    assert forecast.shortfall is True


def test_a_settled_invoice_is_no_longer_an_obligation(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=10_000 * USDC_SCALE, reserve=Decimal("0"))
    _settle_seed(store)
    invoice = _add_invoice(workflow, store, amount=50 * USDC_SCALE, due_in_days=0, number="FC-PAID")
    before = build_forecast(workflow, days=30)
    assert invoice.id in [item.invoice_id for item in before.obligations]

    workflow.evaluate(invoice.id)
    result = workflow.submit_payment(invoice.id)
    assert result["state"] == "ERP_RECORDED"

    after = build_forecast(workflow, days=30)
    assert invoice.id not in [item.invoice_id for item in after.obligations]


def test_a_blocked_invoice_is_still_counted_as_money_owed(tmp_path):
    """Evidence gaps do not cancel a debt, so the forecast must not hide it."""
    _, store, workflow, _ = _workspace(tmp_path, balance_units=10_000 * USDC_SCALE, reserve=Decimal("0"))
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=0, number="FC-OK")

    forecast = build_forecast(workflow, days=30)

    blocked = [item for item in forecast.obligations if not item.payable_by_agent]
    assert blocked, "the seeded suspicious invoice should be an obligation the agent may not pay"
    assert all(item.not_payable_reason for item in blocked)
    assert all(item.amount_units > 0 for item in blocked)
    assert any("cannot be paid yet" in note for note in forecast.notes)


def test_an_expiring_discount_is_valued(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=10_000 * USDC_SCALE, reserve=Decimal("0"))
    _add_invoice(
        workflow,
        store,
        amount=1_000 * USDC_SCALE,
        due_in_days=10,
        number="FC-DISC",
        discount_percent="2.00",
        discount_in_days=2,
    )

    forecast = build_forecast(workflow, days=30)

    discounted = next(item for item in forecast.obligations if item.invoice_number == "FC-DISC")
    assert discounted.discount_value_units == 20 * USDC_SCALE
    assert discounted.discount_deadline == date.today() + timedelta(days=2)
    assert "early_payment_discount_expiring" in discounted.reasons


def test_obligations_beyond_the_horizon_are_reported_not_hidden(tmp_path):
    _, store, workflow, _ = _workspace(tmp_path, balance_units=10_000 * USDC_SCALE, reserve=Decimal("0"))
    _add_invoice(workflow, store, amount=100 * USDC_SCALE, due_in_days=0, number="FC-NOW")
    _add_invoice(workflow, store, amount=400 * USDC_SCALE, due_in_days=60, number="FC-FAR")

    forecast = build_forecast(workflow, days=30)

    assert "FC-FAR" not in [item.invoice_number for item in forecast.obligations]
    assert forecast.beyond_horizon_units >= 400 * USDC_SCALE
    assert any("later than 30 days from now" in note for note in forecast.notes)


def test_the_forecast_endpoint_requires_a_key_and_reports_coverage(tmp_path):
    from fastapi.testclient import TestClient

    from arc_payables.api import create_app

    settings = Settings(
        _env_file=None, database_path=tmp_path / "api-forecast.sqlite3", api_key="k", min_reserve_usdc=Decimal("0")
    )
    app = create_app(settings=settings)
    client = TestClient(app)
    assert client.get("/forecast").status_code == 401
    body = client.get("/forecast?days=45", headers={"X-API-Key": "k"}).json()
    assert body["horizon_days"] == 45
    assert {"balance_usdc", "due_within_horizon_usdc", "shortfall", "obligations", "rationale"} <= set(body)
    assert Decimal(body["coverable_usdc"]) <= Decimal(body["balance_usdc"])


def test_the_forecast_reports_a_short_guard_period_exactly(tmp_path):
    from fastapi.testclient import TestClient

    from arc_payables.api import create_app

    app = create_app(settings=Settings(_env_file=None, database_path=tmp_path / "caps.sqlite3", api_key="k"))
    app.state.workflow.payment_provider.guard_limits = lambda: {"epoch_cap": 200 * USDC_SCALE, "epoch_length": 300}
    caps = TestClient(app).get("/forecast", headers={"X-API-Key": "k"}).json()["guard_caps_usdc"]
    # Rounded to days, five minutes is 0.
    assert caps["epoch_seconds"] == 300
    assert caps["epoch"] == 200
