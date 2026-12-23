"""Evidence that is missing, stale or inconsistent never supports a payment."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from arc_payables.domain import DecisionAction, InvoiceHistory
from arc_payables.ports import AgentRecommendation


def _decide(runtime, *, invoice=None, **changes):
    """The policy's own answer for the demo invoice, with some of its evidence replaced."""
    workflow = runtime["workflow"]
    invoice = invoice or runtime["store"].get_invoice(runtime["legitimate_id"])
    evidence = {**workflow._load_context(invoice), **changes}
    return workflow.policy.evaluate(
        invoice,
        evidence["accounting"],
        evidence["treasury"],
        evidence["screening"],
        AgentRecommendation(action="PAY_NOW", reason="The agent always says pay", material_claims=()),
        history=InvoiceHistory(),
    )


def _failed(decision) -> set[str]:
    return {check.code for check in decision.checks if not check.passed}


def _treasury(runtime, age: timedelta):
    treasury = runtime["payment"].get_balance()
    return replace(treasury, captured_at=treasury.captured_at - age)


def test_complete_evidence_is_payable(runtime):
    decision = _decide(runtime)
    assert (decision.action, _failed(decision)) == (DecisionAction.PAY_NOW, set())


@pytest.mark.parametrize("age", [timedelta(seconds=100), timedelta(seconds=-30)], ids=["stale", "from the future"])
def test_a_balance_that_is_not_current_stops_the_payment(runtime, age):
    assert runtime["settings"].max_treasury_snapshot_age_seconds == 90
    decision = _decide(runtime, treasury=_treasury(runtime, age))
    assert _failed(decision) == {"treasury_fresh"}
    assert decision.action != DecisionAction.PAY_NOW
    (check,) = [check for check in decision.checks if check.code == "treasury_fresh"]
    assert check.overridable is False


def test_lines_that_do_not_add_up_to_the_total_need_a_review(runtime):
    """The accounting record has the same wrong lines, so only the sum shows the problem."""
    invoice = runtime["store"].get_invoice(runtime["legitimate_id"])
    lines = (replace(invoice.lines[0], amount_units=invoice.amount_units - 1), *invoice.lines[1:])
    accounting = runtime["accounting"].get_invoice_evidence(invoice)
    decision = _decide(
        runtime,
        invoice=replace(invoice, lines=lines),
        accounting=replace(accounting, source_invoice_lines=lines),
    )
    assert "invoice_line_total" in _failed(decision)
    assert "accounting_invoice_match" not in _failed(decision)
    assert decision.action == DecisionAction.ESCALATE


def test_an_unknown_supplier_is_never_payable(runtime):
    invoice = runtime["store"].get_invoice(runtime["legitimate_id"])
    accounting = replace(runtime["accounting"].get_invoice_evidence(invoice), supplier=None)
    decision = _decide(runtime, accounting=accounting)
    assert "supplier_record" in _failed(decision)
    assert decision.action != DecisionAction.PAY_NOW


def test_a_currency_without_a_rate_fails_its_check(runtime):
    invoice = replace(runtime["store"].get_invoice(runtime["legitimate_id"]), currency="EUR")
    decision = _decide(runtime, invoice=invoice)
    assert "settlement_currency" in _failed(decision)
    assert decision.action != DecisionAction.PAY_NOW
