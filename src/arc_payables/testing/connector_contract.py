"""The contract every accounting connector must meet, as tests a connector package can run.

Subclass ``AccountingConnectorContract`` in your own test suite and give it a ``ledger`` fixture
that returns a ``LedgerHarness`` for your system::

    from arc_payables.testing.connector_contract import AccountingConnectorContract

    class TestMyLedger(AccountingConnectorContract):
        @pytest.fixture
        def ledger(self, tmp_path):
            return MyLedgerHarness(...)

The harness creates payables in the system under test; the contract then checks what the workflow
relies on. Every check here is something the payment workflow assumes: an import that disagrees
with the ledger's own record, or a write that is not idempotent, can pay a supplier twice.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Protocol

import pytest

from ..domain import PAYABLE_INVOICE_STATUSES
from ..policy import accounting_source_consistency
from ..ports import Settlement

CHAIN_ID = 5_042_002


@dataclass(frozen=True)
class Payable:
    """What the harness created: the ledger's own id and the facts the import must reproduce."""

    external_id: str
    supplier_id: str
    invoice_number: str
    settlement_units: int
    """The payable converted to USDC units at the harness's configured rate."""

    wallet: str
    """The verified payout wallet on the supplier record."""


class LedgerHarness(Protocol):
    connector: Any
    converter: Any
    """A CurrencyConverter configured as the deployment would be for this ledger."""

    def add_payable(self) -> Payable:
        """Create one open, payable invoice for a supplier with a verified wallet, with its order and receipt."""
        ...


def _settlement(payable: Payable, *, fee_units: int = 0) -> Settlement:
    """A settlement for this payable. Its transaction and payment ids are derived from the payable,
    so each payable has its own and repeated writes for one payable share them, on a sandbox that
    keeps every entry between runs as well as on a fresh one."""
    digest = hashlib.sha256(f"arc-payables-contract:{payable.external_id}".encode()).hexdigest()
    return Settlement(
        payment_id="0x" + hashlib.sha256(digest.encode()).hexdigest(),
        transaction_hash="0x" + digest,
        chain_id=CHAIN_ID,
        amount_units=payable.settlement_units,
        fee_units=fee_units,
        settled_on=date.today(),
        simulated=False,
    )


class AccountingConnectorContract:
    """Run against every accounting connector. Provide the ``ledger`` fixture in a subclass."""

    @pytest.fixture
    def ledger(self) -> LedgerHarness:
        raise NotImplementedError("subclass AccountingConnectorContract and provide a ledger fixture")

    def test_it_declares_what_the_workflow_reads(self, ledger):
        connector = ledger.connector
        assert isinstance(connector.name, str) and connector.name
        assert isinstance(connector.requires_measured_fee, bool)
        blocker = connector.writeback_blocker()
        assert blocker is None or (isinstance(blocker, str) and blocker)

    def test_discovery_lists_an_open_payable(self, ledger):
        payable = ledger.add_payable()
        assert payable.external_id in ledger.connector.list_open_payables()

    def test_an_import_agrees_with_the_ledgers_own_record(self, ledger):
        payable = ledger.add_payable()

        invoice, evidence = ledger.connector.import_invoice(payable.external_id)

        assert invoice.purchase_invoice_id == payable.external_id
        assert invoice.supplier_id == payable.supplier_id
        assert invoice.invoice_number == payable.invoice_number
        assert invoice.amount_units == payable.settlement_units
        assert sum(line.amount_units for line in invoice.lines) == invoice.amount_units
        assert evidence.invoice_linked is True
        assert evidence.invoice_status.upper() in PAYABLE_INVOICE_STATUSES
        assert evidence.supplier is not None
        assert evidence.supplier.approved_wallet.lower() == payable.wallet.lower()
        assert evidence.supplier.wallet_verified is True
        consistent, detail = accounting_source_consistency(invoice, evidence, ledger.converter)
        assert consistent, detail

    def test_evidence_for_an_imported_invoice_matches_the_import(self, ledger):
        payable = ledger.add_payable()
        invoice, imported = ledger.connector.import_invoice(payable.external_id)

        evidence = ledger.connector.get_invoice_evidence(replace(invoice, id="local-invoice-id"))

        assert evidence.invoice_linked is True
        assert evidence.source_invoice_amount_units == imported.source_invoice_amount_units
        assert evidence.supplier.approved_wallet == imported.supplier.approved_wallet
        assert evidence.invoice_status == imported.invoice_status

    def test_an_unknown_payable_is_a_lookup_error(self, ledger):
        with pytest.raises(LookupError):
            ledger.connector.import_invoice("no-such-payable-in-this-ledger")

    def test_recording_a_settlement_twice_returns_the_first_entry(self, ledger):
        if ledger.connector.writeback_blocker():
            pytest.skip("writeback is not configured for this ledger")
        payable = ledger.add_payable()
        invoice, _ = ledger.connector.import_invoice(payable.external_id)

        first = ledger.connector.record_payment(invoice, _settlement(payable))
        again = ledger.connector.record_payment(invoice, _settlement(payable))

        assert first.payment_entry_id and first.already_existed is False
        assert again.payment_entry_id == first.payment_entry_id and again.already_existed is True

    def test_a_fee_is_booked_once_and_no_fee_books_nothing(self, ledger):
        if ledger.connector.writeback_blocker():
            pytest.skip("writeback is not configured for this ledger")
        payable = ledger.add_payable()
        invoice, _ = ledger.connector.import_invoice(payable.external_id)
        ledger.connector.record_payment(invoice, _settlement(payable, fee_units=3_000))

        assert ledger.connector.record_fee(invoice, _settlement(payable, fee_units=0)) is None
        first = ledger.connector.record_fee(invoice, _settlement(payable, fee_units=3_000))
        again = ledger.connector.record_fee(invoice, _settlement(payable, fee_units=3_000))
        assert first.payment_entry_id and again.payment_entry_id == first.payment_entry_id
        assert again.already_existed is True

    def test_a_paid_payable_is_no_longer_open_or_payable(self, ledger):
        if ledger.connector.writeback_blocker():
            pytest.skip("writeback is not configured for this ledger")
        payable = ledger.add_payable()
        invoice, _ = ledger.connector.import_invoice(payable.external_id)

        ledger.connector.record_payment(invoice, _settlement(payable))

        assert payable.external_id not in ledger.connector.list_open_payables()
        evidence = ledger.connector.get_invoice_evidence(invoice)
        assert evidence.invoice_status.upper() not in PAYABLE_INVOICE_STATUSES
