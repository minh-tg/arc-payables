"""The built-in mock connector meets the connector contract."""

from __future__ import annotations

import itertools
from datetime import date, timedelta
from decimal import Decimal

import pytest

from arc_payables import seed
from arc_payables.currency import USDCOnlyConverter
from arc_payables.domain import InvoiceLine
from arc_payables.mock_adapters import MockAccountingConnector
from arc_payables.store import SQLiteEvidenceStore
from arc_payables.testing.connector_contract import AccountingConnectorContract, Payable

_ids = itertools.count(1)


class MockLedger:
    def __init__(self, tmp_path):
        self.store = SQLiteEvidenceStore(tmp_path / "ledger.sqlite3")
        self.store.initialize()
        seed.seed_demo(self.store)  # the demo supplier, purchase order and receipt
        self.connector = MockAccountingConnector(
            self.store, invoice_currency="USD", settlement_to_invoice_rate=Decimal("1")
        )
        self.converter = USDCOnlyConverter(invoice_currency="USD", settlement_to_invoice_rate=Decimal("1"))

    def add_payable(self) -> Payable:
        number = next(_ids)
        external_id = f"PINV-CONTRACT-{number}"
        units = 250 * 10**6
        payable = seed._erp_payable(
            external_id=external_id,
            invoice_number=f"CONTRACT-{number}",
            amount_units=units,
            invoice_currency="USD",
            invoice_date=date.today() - timedelta(days=5),
            due_date=date.today(),
            lines=(InvoiceLine("INDUSTRIAL-FILTER", "10", units, "POL-ACME-2026-001-1", ("PRL-ACME-2026-001-1",)),),
            purchase_order_ids=("PO-ACME-2026-001",),
            receipt_ids=("PR-ACME-2026-001",),
            payment_terms="Net 7",
        )
        self.store.seed_fixture("erp_payable", external_id, payable)
        return Payable(external_id, seed.SUPPLIER_ID, f"CONTRACT-{number}", units, seed.APPROVED_WALLET)


class TestMockConnector(AccountingConnectorContract):
    @pytest.fixture
    def ledger(self, tmp_path):
        return MockLedger(tmp_path)


_shared: dict = {}


class TestMockConnectorOnALedgerThatKeepsItsData(AccountingConnectorContract):
    """A real sandbox keeps every payable and entry between tests; the contract must still pass."""

    @pytest.fixture
    def ledger(self, tmp_path_factory):
        if "ledger" not in _shared:
            _shared["ledger"] = MockLedger(tmp_path_factory.mktemp("persistent"))
        return _shared["ledger"]


def test_each_payable_is_settled_under_its_own_transaction():
    from arc_payables.testing.connector_contract import _settlement

    first = Payable("PINV-A", "SUP", "A", 1, "0x" + "11" * 20)
    second = Payable("PINV-B", "SUP", "B", 1, "0x" + "11" * 20)
    assert _settlement(first).transaction_hash != _settlement(second).transaction_hash
    assert _settlement(first).transaction_hash == _settlement(first, fee_units=5).transaction_hash
