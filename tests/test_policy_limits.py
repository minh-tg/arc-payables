"""What happens exactly at a limit, where "more than" and "at least" give different answers."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest

from arc_payables.currency import USDCOnlyConverter
from arc_payables.domain import USDC_SCALE
from arc_payables.policy import payment_window, read_recorded_invoices

TODAY = date(2026, 6, 15)
ONE_UNIT = Decimal("0.000001")


def _check(result: dict, code: str) -> dict:
    return next(check for check in result["decision"]["policy_checks"] if check["code"] == code)


@pytest.mark.parametrize(("above", "allowed"), [(Decimal(0), True), (ONE_UNIT, False)])
def test_a_payment_may_use_everything_above_the_reserve_and_nothing_of_it(runtime, above, allowed):
    balance = Decimal(runtime["payment"].get_balance().balance_units) / USDC_SCALE
    runtime["settings"].min_reserve_usdc = balance - 250 + above
    result = runtime["workflow"].evaluate(runtime["legitimate_id"])
    assert _check(result, "cash_reserve")["passed"] is allowed
    assert result["state"] == ("ELIGIBLE" if allowed else "ESCALATED")


def test_a_payment_of_nothing_is_not_a_payment(runtime):
    workflow = runtime["workflow"]
    invoice = replace(runtime["store"].get_invoice(runtime["legitimate_id"]), amount_units=0)
    context = workflow._load_context(invoice)
    assert context["reserve_breach"] is True
    decision = workflow._decide(
        invoice, context, workflow.agent.recommend(workflow._agent_context(invoice, context)), None
    )
    assert not next(check for check in decision.checks if check.code == "cash_reserve").passed


@pytest.mark.parametrize("over", [False, True])
def test_the_agent_is_told_about_the_same_limits_the_policy_applies(runtime, over):
    workflow, settings, invoice_id = runtime["workflow"], runtime["settings"], runtime["legitimate_id"]
    balance = Decimal(runtime["payment"].get_balance().balance_units) / USDC_SCALE
    settings.max_invoice_usdc = Decimal(250) - (ONE_UNIT if over else 0)
    settings.min_reserve_usdc = balance - 250 + (ONE_UNIT if over else 0)
    result = workflow.evaluate(invoice_id)
    context = workflow._load_context(runtime["store"].get_invoice(invoice_id))
    assert context["over_limit"] is over
    assert context["reserve_breach"] is over
    assert _check(result, "amount_limit")["passed"] is not over
    assert _check(result, "cash_reserve")["passed"] is not over


def test_the_last_day_of_the_payment_window_is_inside_it(runtime):
    settings = runtime["settings"]
    invoice = replace(
        runtime["store"].get_invoice(runtime["legitimate_id"]), discount_percent=None, discount_deadline=None
    )
    last = TODAY + timedelta(days=settings.payment_due_window_days)
    assert payment_window(settings, replace(invoice, due_date=last), TODAY)[0] is True
    assert payment_window(settings, replace(invoice, due_date=last + timedelta(days=1)), TODAY)[0] is False


@pytest.mark.parametrize(("percent", "early"), [("2.00", False), ("2.01", True)])
def test_a_discount_has_to_be_better_than_the_minimum(runtime, percent, early):
    runtime["settings"].discount_min_percent = Decimal(2)
    today = date.today()
    invoice = replace(
        runtime["store"].get_invoice(runtime["legitimate_id"]),
        due_date=today + timedelta(days=30),
        discount_percent=percent,
        discount_deadline=today,
    )
    assert payment_window(runtime["settings"], invoice, today)[1] is early
    assert runtime["workflow"]._load_context(invoice)["discount_due"] is early


class _ZeroConverter(USDCOnlyConverter):
    """A plug-in converter that returns 0. The built-in ones return None instead."""

    def settlement_amount_usdc(self, amount_units, currency):
        return amount_units


def _settled(runtime, *, permit_units: int, invoice_units: int):
    invoice = replace(runtime["store"].get_invoice(runtime["legitimate_id"]), amount_units=invoice_units)
    payment = {"settled_at": "2026-06-01T10:00:00+00:00", "permit": {"amount_units": permit_units}}

    class Store:
        def invoices_with_payments(self):
            return [(invoice, "ERP_RECORDED", payment)]

    (recorded,) = read_recorded_invoices(Store(), _ZeroConverter("USD"))
    return recorded.settled


def test_a_payment_without_an_amount_does_not_enter_the_supplier_history(runtime):
    assert _settled(runtime, permit_units=100, invoice_units=300).amount_units == 100
    # A permit without a usable amount falls back to the invoice's own.
    assert _settled(runtime, permit_units=0, invoice_units=300).amount_units == 300
    assert _settled(runtime, permit_units=0, invoice_units=0) is None
