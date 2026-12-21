"""An approval is bound to what the reviewer saw, not to the treasury balance at that moment.

The evidence hash covers the balance, so paying any other invoice used to void every approval in
the queue and send each one back to a person. A reviewer judges the invoice, the supplier and the
screening; the balance is checked again at payment time by the reserve check. Only an approval that
waived the reserve itself stays tied to the balance it was given against.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arc_payables import seed
from arc_payables.api import create_app
from arc_payables.domain import InvoiceLine
from arc_payables.settings import Settings


@pytest.fixture
def workflow(tmp_path: Path):
    settings = Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", max_invoice_usdc=Decimal(200))
    app = create_app(settings=settings)
    TestClient(app)
    flow = app.state.workflow
    seed.seed_demo(flow.store)
    return flow


def _payable(flow, external_id: str, amount: int) -> str:
    payable = seed._erp_payable(
        external_id=external_id,
        invoice_number=f"ACME-{external_id}",
        amount_units=amount * 10**6,
        invoice_currency="USD",
        invoice_date=date.today() - timedelta(days=20),
        due_date=date.today(),
        lines=(
            InvoiceLine("INDUSTRIAL-FILTER", "10", amount * 10**6, "POL-ACME-2026-001-1", ("PRL-ACME-2026-001-1",)),
        ),
        purchase_order_ids=("PO-ACME-2026-001",),
        receipt_ids=("PR-ACME-2026-001",),
        payment_terms="Net 7",
    )
    flow.store.seed_fixture("erp_payable", external_id, payable)
    invoice = seed._local_invoice(payable, Decimal("1"), payee_address=seed.APPROVED_WALLET)
    return flow.create_invoice(invoice, str(uuid.uuid4()))[0].id


def _approve(flow, invoice_id: str) -> list[str]:
    decision = flow.evaluate(invoice_id)["decision"]
    needed = [
        c["code"] for c in decision["policy_checks"] if c["requires_human"] and c["overridable"] and not c["passed"]
    ]
    result = flow.approve(
        invoice_id, {"reviewer": "controller", "approved": True, "note": "checked", "acknowledged_checks": needed}
    )
    assert result["decision"]["action"] == "PAY_NOW"
    return needed


def test_paying_one_invoice_keeps_the_approval_on_another(workflow):
    first, second = _payable(workflow, "PINV-ONE", 250), _payable(workflow, "PINV-TWO", 249)
    assert _approve(workflow, first) == ["amount_limit"]
    _approve(workflow, second)

    workflow.submit_payment(first)

    assert workflow.evaluate(second)["decision"]["action"] == "PAY_NOW"
    assert workflow.submit_payment(second)["payment"]["confirmation_status"] == "CONFIRMED"


def test_an_approval_still_lapses_when_the_supplier_facts_change(workflow):
    invoice_id = _payable(workflow, "PINV-ONE", 250)
    _approve(workflow, invoice_id)
    supplier_id = workflow.store.get_invoice(invoice_id).supplier_id
    supplier = workflow.store.get_fixture("supplier", supplier_id)
    workflow.store.seed_fixture("supplier", supplier_id, {**supplier, "name": supplier["name"] + " Ltd"})

    assert workflow.evaluate(invoice_id)["decision"]["action"] == "ESCALATE"


def test_an_approval_that_waived_the_reserve_lapses_when_the_balance_moves(workflow):
    reserve_waived = _payable(workflow, "PINV-BIG", 3_100)
    needed = _approve(workflow, reserve_waived)
    assert "cash_reserve" in needed
    other = _payable(workflow, "PINV-SMALL", 100)
    workflow.evaluate(other)
    workflow.submit_payment(other)

    assert workflow.evaluate(reserve_waived)["decision"]["action"] == "ESCALATE"
