from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .accounting import (
    AccountingMappingError,
    compute_fee_expense,
    compute_payment_entry_amounts,
    fee_entry_amounts,
    journal_entry_fields,
    payload_fields,
)
from .domain import (
    USDC_SCALE,
    AccountingEvidence,
    ERPWriteResult,
    InvoiceLine,
    InvoiceRecord,
    PurchaseOrderEvidence,
    PurchaseOrderLine,
    ReceiptEvidence,
    ReceiptLine,
    ScreeningStatus,
    SupplierRecord,
)
from .ports import PaymentMapping, Receivable
from .settings import Settings

PAYMENT_REFERENCE = "{prefix}:{tx_hash}"
"""Reference number on the Payment Entry: the Arc transaction that settled it, prefixed with its
network (ARC-TESTNET or ARC), so a testnet payment can never be read as a mainnet one."""

FEE_REFERENCE = "{prefix}-FEE:{tx_hash}"
"""Reference number on the network-fee Journal Entry for the same transaction."""

SIMULATED_PAYMENT_REFERENCE = "SIMULATED:{tx_hash}"
"""Reference number of a simulated payment: the hash is made up and exists on no chain, so the books must
not present it as an Arc transaction."""

SIMULATED_FEE_REFERENCE = "SIMULATED-FEE:{tx_hash}"


def create_accounting_connector(settings, store) -> FrappeAccountingConnector:
    """Entry-point factory for ACCOUNTING_PROVIDER=frappe."""
    return FrappeAccountingConnector(settings)


#: Documents asked for at once when a list is read to the end.
PAGE_SIZE = 200


#: How many cancelled bills are read back from a corrected one.
MAX_CORRECTIONS = 20


class FrappeAdapterError(RuntimeError):
    def __init__(self, status_code: int | None, operation: str, *, uncertain: bool | None = None):
        self.status_code = status_code
        self.uncertain = (
            (operation in {"request timeout", "request"} or (status_code is not None and status_code >= 500))
            if uncertain is None
            else uncertain
        )
        super().__init__(f"ERPNext {operation} failed" + (f" (HTTP {status_code})" if status_code else ""))


class FrappeAccountingConnector:
    """Frappe REST API v1 adapter; it never creates ERP documents before settlement."""

    name = "frappe"
    #: ERPNext books the fee as its own Journal Entry, so it waits for the measured figure.
    requires_measured_fee = True
    #: Exercised against a live ERPNext sandbox, including a real Arc Testnet payment booked from a bill.
    supports_mainnet = True

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        self.base_url = (settings.frappe_url or "").rstrip("/")
        self.client = client or httpx.Client(timeout=settings.frappe_timeout_seconds)
        self._verified_api_user = False

    @property
    def simulated(self) -> bool:
        """Whether payments made now are simulated. One made earlier says so itself: the setting may have changed."""
        return str(getattr(self.settings, "payment_provider", "") or "").lower() == "mock"

    def _reference_prefix(self, chain_id: int | None) -> str:
        """The network prefix for a settlement on this chain, or the configured network's."""
        from .domain import network_for_chain_id

        network = network_for_chain_id(chain_id) if chain_id is not None else None
        return (network or self.settings.network).reference_prefix

    def payment_reference(self, tx_hash: str, chain_id: int | None = None, simulated: bool | None = None) -> str:
        """The Payment Entry reference for a settlement. Writing and finding use this one method."""
        made_up = self.simulated if simulated is None else simulated
        return (SIMULATED_PAYMENT_REFERENCE if made_up else PAYMENT_REFERENCE).format(
            prefix=self._reference_prefix(chain_id), tx_hash=tx_hash
        )

    def fee_reference(self, tx_hash: str, chain_id: int | None = None, simulated: bool | None = None) -> str:
        """The fee Journal Entry reference for a settlement."""
        made_up = self.simulated if simulated is None else simulated
        return (SIMULATED_FEE_REFERENCE if made_up else FEE_REFERENCE).format(
            prefix=self._reference_prefix(chain_id), tx_hash=tx_hash
        )

    def writeback_blocker(self) -> str | None:
        return None if self.settings.frappe_accounting_ready else "ACCOUNTING_MAPPING_INCOMPLETE"

    def probe(self) -> str:
        """One read that proves the URL, the credentials and the permissions together."""
        rows = self.list_documents("Company", [], ["name"], limit=1)
        return f"the ledger answered with {len(rows)} company record(s)"

    def mapping(self) -> PaymentMapping:
        """The configured ERPNext accounts, currencies and rates a settlement is booked with."""
        settings = self.settings
        return PaymentMapping(
            company=settings.frappe_company or "",
            paid_from=settings.frappe_paid_from_account or "",
            paid_to=settings.frappe_paid_to_account or "",
            mode_of_payment=settings.frappe_mode_of_payment or "",
            source_currency=settings.frappe_settlement_currency or "",
            target_currency=settings.frappe_target_currency or "",
            company_currency=settings.frappe_company_currency or "",
            invoice_currency=settings.frappe_invoice_currency or "",
            source_exchange_rate=str(settings.frappe_source_exchange_rate),
            target_exchange_rate=str(settings.frappe_target_exchange_rate),
            fee_account=settings.frappe_fee_account or "",
            fee_currency=settings.frappe_fee_currency or "",
            cost_center=settings.frappe_cost_center or "",
        )

    def record_payment(self, invoice: InvoiceRecord, settlement) -> ERPWriteResult:
        return self.create_payment_entry(
            invoice,
            settlement.transaction_hash,
            self.mapping(),
            settlement.settled_on,
            chain_id=settlement.chain_id,
            settled_at=settlement.settled_at,
            simulated=settlement.simulated,
        )

    def record_fee(self, invoice: InvoiceRecord, settlement) -> ERPWriteResult | None:
        return self.create_fee_expense(
            invoice,
            settlement.transaction_hash,
            settlement.fee_units,
            self.mapping(),
            settlement.settled_on,
            chain_id=settlement.chain_id,
            settled_at=settlement.settled_at,
            paid_units=settlement.amount_units,
            simulated=settlement.simulated,
        )

    def fee_source(self, simulated: bool | None = None) -> str:
        """Where the fee figure comes from, for the remark on the fee entry."""
        if self.simulated if simulated is None else simulated:
            return "simulated, no transaction exists"
        provider = str(getattr(self.settings, "payment_provider", "") or "").lower()
        return {
            "circle": "the sum of the network fees Circle reported for this payment's operations",
            "local": "measured from this payment's transaction receipts on chain",
        }.get(provider, "as reported by the payment provider")

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.settings.frappe_api_key and self.settings.frappe_api_secret)

    def _headers(self) -> dict[str, str]:
        if not self.configured:
            raise FrappeAdapterError(None, "configuration")
        return {
            "Authorization": f"token {self.settings.frappe_api_key}:{self.settings.frappe_api_secret}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, *, params: dict | None = None, json_body: dict | None = None) -> dict:
        if path != "/api/method/frappe.auth.get_logged_user" and not self._verified_api_user:
            identity = self._send("GET", "/api/method/frappe.auth.get_logged_user")
            username = identity.get("message")
            if not isinstance(username, str) or not username.strip():
                raise FrappeAdapterError(None, "could not verify API user")
            if username.strip().lower() == "administrator":
                raise FrappeAdapterError(None, "Administrator credentials are not permitted")
            self._verified_api_user = True
        return self._send(method, path, params=params, json_body=json_body)

    def _send(self, method: str, path: str, *, params: dict | None = None, json_body: dict | None = None) -> dict:
        try:
            response = self.client.request(
                method,
                f"{self.base_url}{path}",
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        except httpx.TimeoutException as exc:
            raise FrappeAdapterError(None, "request timeout") from exc
        except httpx.HTTPError as exc:
            raise FrappeAdapterError(None, "request") from exc
        if response.status_code >= 400:
            raise FrappeAdapterError(response.status_code, "REST request")
        try:
            payload = response.json()
        except ValueError as exc:
            raise FrappeAdapterError(response.status_code, "invalid response", uncertain=method == "POST") from exc
        if not isinstance(payload, dict):
            raise FrappeAdapterError(response.status_code, "invalid response", uncertain=method == "POST")
        return payload

    def get_document(self, doctype: str, name: str) -> dict:
        path = f"/api/resource/{quote(doctype, safe='')}/{quote(name, safe='')}"
        return self._request("GET", path).get("data", {})

    def list_documents(
        self, doctype: str, filters: list, fields: list[str], limit: int = 20, order_by: str | None = None
    ) -> list[dict]:
        params = {
            "filters": __import__("json").dumps(filters, separators=(",", ":")),
            "fields": __import__("json").dumps(fields, separators=(",", ":")),
            "limit_page_length": limit,
        }
        if order_by:
            params["order_by"] = order_by
        return self._request("GET", f"/api/resource/{quote(doctype, safe='')}", params=params).get("data", [])

    def list_every_document(self, doctype: str, filters: list, fields: list[str]) -> list[dict]:
        """Every match, read page by page in the order of the names.

        Each page starts after the last name already read. Counting positions instead would skip a document
        whenever an earlier one is paid while the pages are being read.
        """
        found: dict[str, dict] = {}
        after: list = []
        while True:
            page = self.list_documents(doctype, [*filters, *after], fields, limit=PAGE_SIZE, order_by="name asc")
            names = [str(row["name"]) for row in page if row.get("name")]
            if found.keys() & set(names):
                raise FrappeAdapterError(None, f"reading every {doctype} (the same page came twice)")
            found.update(zip(names, (row for row in page if row.get("name")), strict=True))
            if len(page) < PAGE_SIZE or not names:
                return list(found.values())
            after = [["name", ">", names[-1]]]

    def import_invoice(self, external_id: str) -> tuple[InvoiceRecord, AccountingEvidence]:
        raw = self.get_document("Purchase Invoice", external_id)
        supplier_id = str(raw.get("supplier") or "")
        if not supplier_id:
            raise FrappeAdapterError(None, "Purchase Invoice missing Supplier")
        invoice_number = str(raw.get("bill_no") or raw.get("supplier_invoice_no") or raw.get("name") or external_id)
        invoice_date = self._date(raw.get("bill_date") or raw.get("posting_date"))
        due_date = self._date(raw.get("due_date"))
        currency = str(raw.get("currency") or "").upper()
        grand_total_erp = self._amount_units(raw.get("grand_total"))
        invoice_items = raw.get("items") or []
        # The ERP document is denominated in the accounting currency; the local invoice and the
        # on-chain authorization are denominated in the settlement currency. Convert once, at the
        # explicitly configured rate, and refuse anything that does not divide exactly.
        grand_total = self._settlement_units_from_erp(grand_total_erp, currency)
        lines = self._settlement_lines_from_erp(raw, currency)
        if lines and sum(line.amount_units for line in lines) != grand_total:
            raise FrappeAdapterError(
                None,
                "converted Purchase Invoice lines do not sum to the converted grand total at the configured rate",
            )
        po_ids = tuple(
            sorted({str(item.get("purchase_order")) for item in invoice_items if item.get("purchase_order")})
        )
        receipt_ids = tuple(
            sorted({str(item.get("purchase_receipt")) for item in invoice_items if item.get("purchase_receipt")})
        )
        supplier = self._supplier(supplier_id)
        payee_field = getattr(self.settings, "frappe_invoice_payee_field", None)
        invoice = InvoiceRecord(
            id=str(__import__("uuid").uuid4()),
            supplier_id=supplier_id,
            invoice_number=invoice_number,
            invoice_date=invoice_date,
            due_date=due_date,
            amount_units=grand_total,
            currency=self.settings.settlement_currency,
            invoice_payee_address=(raw.get(payee_field) if payee_field else None),
            lines=lines,
            purchase_invoice_id=external_id,
            purchase_order_ids=po_ids,
            receipt_ids=receipt_ids,
            payment_terms=str(raw.get("payment_terms_template") or "") or None,
            source_document_hash=None,
        )
        orders = tuple(self._purchase_order(order_id) for order_id in po_ids)
        receipts = tuple(self._receipt(receipt_id) for receipt_id in receipt_ids)
        matches = self._bills_with_number(supplier_id, invoice_number)
        duplicate = next((row["name"] for row in matches if row.get("name") != external_id), None)
        evidence = AccountingEvidence(
            supplier=supplier,
            purchase_orders=orders,
            receipts=receipts,
            duplicate_invoice_id=duplicate,
            invoice_status=self._payable_status(raw),
            screening=ScreeningStatus.UNAVAILABLE,
            invoice_linked=True,
            source_invoice_amount_units=grand_total,
            source_invoice_currency=currency,
            source_invoice_number=invoice_number,
            source_supplier_id=supplier_id,
            source_invoice_id=str(raw.get("name") or external_id),
            source_invoice_lines=lines,
            corrects_invoice_ids=self._corrected_bills(raw),
        )
        return invoice, evidence

    def get_invoice_evidence(self, invoice: InvoiceRecord) -> AccountingEvidence:
        if not invoice.purchase_invoice_id:
            supplier = self._supplier(invoice.supplier_id)
            matches = self._bills_with_number(invoice.supplier_id, invoice.invoice_number)
            duplicate = next((row["name"] for row in matches), None)
            # Fail closed: without a linked Purchase Invoice there is no accounting source
            # of truth for amount, currency, lines, or payable state.
            return AccountingEvidence(
                supplier=supplier,
                purchase_orders=(),
                receipts=(),
                duplicate_invoice_id=duplicate,
                invoice_status="UNVERIFIED",
                screening=ScreeningStatus.UNAVAILABLE,
                invoice_linked=False,
            )
        raw = self.get_document("Purchase Invoice", invoice.purchase_invoice_id)
        supplier_id = str(raw.get("supplier") or invoice.supplier_id)
        supplier = self._supplier(supplier_id)
        po_ids = invoice.purchase_order_ids or tuple(
            sorted({str(item.get("purchase_order")) for item in raw.get("items", []) if item.get("purchase_order")})
        )
        receipt_ids = invoice.receipt_ids or tuple(
            sorted({str(item.get("purchase_receipt")) for item in raw.get("items", []) if item.get("purchase_receipt")})
        )
        orders = tuple(self._purchase_order(item) for item in po_ids)
        receipts = tuple(self._receipt(item) for item in receipt_ids)
        source_lines = self._invoice_lines(raw)
        source_amount = self._amount_units(raw.get("grand_total"))
        source_currency = str(raw.get("currency") or "").upper()
        source_number = str(
            raw.get("bill_no") or raw.get("supplier_invoice_no") or raw.get("name") or invoice.purchase_invoice_id
        )
        matches = self._bills_with_number(supplier_id, invoice.invoice_number)
        duplicate = next((row["name"] for row in matches if row.get("name") != invoice.purchase_invoice_id), None)
        return AccountingEvidence(
            supplier,
            orders,
            receipts,
            duplicate,
            self._payable_status(raw),
            ScreeningStatus.UNAVAILABLE,
            True,
            source_amount,
            source_currency,
            source_number,
            supplier_id,
            str(raw.get("name") or invoice.purchase_invoice_id),
            source_lines,
        )

    def _corrected_bills(self, raw: dict) -> tuple[str, ...]:
        """The cancelled bills a corrected one replaces, newest first.

        Only their names are read. A bill can be cancelled because something on it can't be paid or converted.
        """
        bills: list[str] = []
        bill = str(raw.get("amended_from") or "")
        while bill and bill not in bills and len(bills) < MAX_CORRECTIONS:
            bills.append(bill)
            bill = str(self.get_document("Purchase Invoice", bill).get("amended_from") or "")
        return tuple(bills)

    def _bills_with_number(self, supplier_id: str, invoice_number: str) -> list[dict]:
        """The supplier's bills with this number, without cancelled ones.

        ERPNext corrects a submitted bill by cancelling it and submitting a copy with the same number.
        """
        filters = [["supplier", "=", supplier_id], ["bill_no", "=", invoice_number], ["docstatus", "!=", 2]]
        return self.list_documents("Purchase Invoice", filters, ["name"], limit=20)

    def list_open_payables(self) -> list[str]:
        """Submitted Purchase Invoices the company still owes money on.

        The filter is the statement of the fact, not a status vocabulary: a submitted document with
        a positive outstanding amount is a payable. That keeps discovery from drifting when ERPNext
        renames a business status, and it cannot surface a draft, a cancelled invoice or a settled
        one. Recording what an agent may pay is still the policy's decision, not this one.
        """
        if not self.configured:
            return []
        filters = [["docstatus", "=", 1], ["outstanding_amount", ">", 0]]
        if self.settings.frappe_company:
            # One site can hold several companies. Paying another company's bill from this wallet
            # would only fail at writeback, after the money moved.
            filters.append(["company", "=", self.settings.frappe_company])
        rows = self.list_every_document("Purchase Invoice", filters, ["name", "due_date"])
        # The worker takes in a limited number per pass, so what is due first comes first.
        rows.sort(key=lambda row: (str(row.get("due_date") or "9999-12-31"), str(row["name"])))
        return [str(row["name"]) for row in rows]

    def list_receivables(self) -> list[Receivable]:
        """Open Sales Invoices: money customers still owe us, expected on the due date.

        Only submitted documents with an outstanding amount count, and only with that amount: a part that
        was paid is already in the balance, and a credit note leaves less to come in. An amount in another
        currency is skipped rather than guessed at, because the forecast converts once at the configured rate.
        """
        if not self.configured:
            return []
        filters: list = [["docstatus", "=", 1], ["outstanding_amount", ">", 0]]
        if self.settings.frappe_company:
            filters.append(["company", "=", self.settings.frappe_company])
        rows = self.list_every_document(
            "Sales Invoice",
            filters,
            [
                "name",
                "customer",
                "po_no",
                "outstanding_amount",
                "party_account_currency",
                "currency",
                "due_date",
                "posting_date",
            ],
        )
        receivables: list[Receivable] = []
        for row in rows:
            # ERPNext keeps the outstanding amount in the currency of the customer's account.
            currency = str(row.get("party_account_currency") or row.get("currency") or "").upper()
            try:
                amount = self._settlement_units_from_erp(self._amount_units(row.get("outstanding_amount")), currency)
            except FrappeAdapterError:
                continue
            expected = row.get("due_date") or row.get("posting_date")
            try:
                expected_date = self._date(expected)
            except FrappeAdapterError:
                continue
            receivables.append(
                Receivable(
                    external_id=str(row.get("name")),
                    customer=str(row.get("customer") or ""),
                    reference=str(row.get("po_no") or row.get("name")),
                    amount_units=amount,
                    currency=self.settings.settlement_currency,
                    expected_date=expected_date,
                    source="erp:sales-invoice",
                )
            )
        return receivables

    def find_payment_entry(self, payment_reference: str) -> dict | None:
        rows = self.list_documents(
            "Payment Entry",
            [["reference_no", "=", payment_reference]],
            ["name", "reference_no", "party_type", "party", "paid_amount", "received_amount", "docstatus"],
            limit=3,
        )
        if len(rows) > 1:
            raise FrappeAdapterError(None, "duplicate Payment Entry reference; reconciliation required")
        return self.get_document("Payment Entry", str(rows[0]["name"])) if rows else None

    def create_payment_entry(
        self,
        invoice: InvoiceRecord,
        tx_hash: str,
        mapping: PaymentMapping,
        posting_date: date | None = None,
        *,
        chain_id: int | None = None,
        settled_at: datetime | None = None,
        simulated: bool | None = None,
    ) -> ERPWriteResult:
        reference = self.payment_reference(tx_hash, chain_id, simulated)
        existing = self.find_payment_entry(reference)
        if existing:
            self._verify_existing_entry(existing, invoice, mapping)
            name = str(existing["name"])
            if int(existing.get("docstatus") or 0) == 1:
                return ERPWriteResult(name, 1, already_existed=True)
            self._submit_document(existing, "Payment Entry")
            return ERPWriteResult(name, 1, already_existed=True)
        if not invoice.purchase_invoice_id:
            raise FrappeAdapterError(None, "Purchase Invoice link is required for Payment Entry")
        if not self.settings.frappe_accounting_ready:
            raise FrappeAdapterError(None, "account/currency/exchange-rate/fee mapping is incomplete")
        self._verify_account_mapping(invoice, mapping)
        self._require_full_balance(invoice)

        booked_on = self._ledger_day(posting_date, settled_at)
        amount_usdc = Decimal(invoice.amount_units) / Decimal(USDC_SCALE)
        try:
            amounts = compute_payment_entry_amounts(
                invoice.amount_units,
                source_currency=mapping.source_currency,
                target_currency=mapping.target_currency,
                company_currency=mapping.company_currency,
                source_exchange_rate=mapping.source_exchange_rate,
                target_exchange_rate=mapping.target_exchange_rate,
            )
        except AccountingMappingError as exc:
            raise FrappeAdapterError(None, f"accounting mapping is invalid: {exc}") from exc
        if amounts.supplier_amount != amount_usdc:  # defensive: the supplier amount is never adjusted
            raise FrappeAdapterError(None, "computed supplier amount differs from the authorized invoice amount")

        payload: dict[str, Any] = {
            "doctype": "Payment Entry",
            "payment_type": "Pay",
            "party_type": "Supplier",
            "party": invoice.supplier_id,
            "company": mapping.company,
            "posting_date": booked_on,
            "mode_of_payment": mapping.mode_of_payment,
            "paid_from": mapping.paid_from,
            "paid_to": mapping.paid_to,
            "source_exchange_rate": mapping.source_exchange_rate,
            "target_exchange_rate": mapping.target_exchange_rate,
            "reference_no": reference,
            "reference_date": booked_on,
            **payload_fields(amounts, invoice.purchase_invoice_id or ""),
        }
        try:
            created = self._request("POST", "/api/resource/Payment%20Entry", json_body=payload).get("data", {})
        except FrappeAdapterError:
            # POST may have committed before a timeout. The next explicit retry searches by
            # the stable Arc tx hash reference before attempting any second insert.
            raise
        name = str(created.get("name") or "")
        if not name:
            raise FrappeAdapterError(None, "Payment Entry create response missing record name", uncertain=True)
        self._submit_document(created, "Payment Entry")
        return ERPWriteResult(name, 1)

    def create_fee_expense(
        self,
        invoice: InvoiceRecord,
        tx_hash: str,
        fee_units: int,
        mapping: PaymentMapping,
        posting_date: date | None = None,
        *,
        chain_id: int | None = None,
        settled_at: datetime | None = None,
        paid_units: int | None = None,
        simulated: bool | None = None,
    ) -> ERPWriteResult | None:
        """Book the Arc network fee as our own expense, keyed to the transaction.

        `paid_units` is what the supplier got, for the remark. The invoice can name another amount by now.

        The fee is deliberately not part of the Payment Entry: ERPNext subtracts a deduction from what
        the party receives, and attributes any gap between the outflow and the party amount to exchange
        gain/loss, so a fee we absorb has no place in that document.
        """
        if fee_units <= 0:
            return None
        reference = self.fee_reference(tx_hash, chain_id, simulated)
        existing = self.find_fee_expense(reference)
        # An earlier version left drafts with the same number on both lines at a rate other than 1. ERPNext never
        # submits those, so the lines are written again.
        unbalanced = bool(
            existing
            and int(existing.get("docstatus") or 0) == 0
            and existing.get("total_debit") != existing.get("total_credit")
        )
        if existing and not unbalanced:
            self._verify_existing_fee_entry(existing, fee_units, mapping)
            name = str(existing["name"])
            if int(existing.get("docstatus") or 0) == 1:
                return ERPWriteResult(name, 1, already_existed=True)
            self._submit_document(existing, "Journal Entry")
            return ERPWriteResult(name, 1, already_existed=True)
        if not self.settings.frappe_accounting_ready:
            raise FrappeAdapterError(None, "account/currency/exchange-rate/fee mapping is incomplete")
        # A failed payment leaves its bill open, so the bill can be cancelled or deleted. The fee does not depend on it.
        self._verify_account_mapping(invoice, mapping, with_bill=paid_units != 0)

        booked_on = self._ledger_day(posting_date, settled_at)
        try:
            amounts = compute_fee_expense(
                fee_units,
                company_currency=mapping.company_currency,
                source_currency=mapping.source_currency,
                smallest_unit=self._currency_smallest_unit(mapping.company_currency),
                tx_hash=tx_hash,
                supplier_amount_units=invoice.amount_units if paid_units is None else paid_units,
                fee_source=self.fee_source(simulated),
                exchange_rate=mapping.source_exchange_rate,
            )
        except AccountingMappingError as exc:
            raise FrappeAdapterError(None, f"network-fee expense is invalid: {exc}") from exc
        payload = journal_entry_fields(
            amounts,
            company=mapping.company,
            fee_account=mapping.fee_account,
            settlement_account=mapping.paid_from,
            cost_center=mapping.cost_center,
            reference=reference,
            posting_date=booked_on,
            settlement_exchange_rate=mapping.source_exchange_rate,
            multi_currency=self._account_currency(mapping.paid_from).upper() != mapping.company_currency.upper(),
        )
        if existing:
            path = f"/api/resource/Journal%20Entry/{quote(str(existing['name']), safe='')}"
            created = self._request("PUT", path, json_body=payload).get("data", {})
        else:
            created = self._request("POST", "/api/resource/Journal%20Entry", json_body=payload).get("data", {})
        name = str(created.get("name") or "")
        if not name:
            raise FrappeAdapterError(None, "Journal Entry create response missing record name", uncertain=True)
        self._submit_document(created, "Journal Entry")
        return ERPWriteResult(name, 1)

    def _ledger_day(self, settled_on: date | None, settled_at: datetime | None) -> str:
        """The booking date on the ERPNext site's calendar, which can be on another day than this server's.

        FRAPPE_TIME_ZONE states the site's zone. It is not looked up: the REST API answers with the API user's
        own zone where that user has one, and only a System Manager can read the site's.
        """
        if settled_at is None or not self.settings.frappe_time_zone:
            return self._booking_date(settled_on)
        zone = ZoneInfo(self.settings.frappe_time_zone)
        return self._booking_date(settled_at.astimezone(zone).date(), datetime.now(zone).date())

    @staticmethod
    def _booking_date(settled_on: date | None, today: date | None = None) -> str:
        """The day the money moved, so a late retry does not move the entry into a later period.

        Never later than today: a clock-skewed or malformed settlement time cannot post to the future.
        """
        today = today or date.today()
        return min(settled_on, today).isoformat() if settled_on else today.isoformat()

    def find_fee_expense(self, reference: str) -> dict | None:
        rows = self.list_documents(
            "Journal Entry",
            [["cheque_no", "=", reference]],
            ["name", "cheque_no", "company", "docstatus"],
            limit=3,
        )
        if len(rows) > 1:
            raise FrappeAdapterError(None, "duplicate network-fee Journal Entry; reconciliation required")
        return self.get_document("Journal Entry", str(rows[0]["name"])) if rows else None

    def _verify_existing_fee_entry(self, row: dict, fee_units: int, mapping: PaymentMapping) -> None:
        if row.get("company") != mapping.company:
            raise FrappeAdapterError(None, "existing network-fee Journal Entry belongs to another company")
        lines = row.get("accounts") or []
        debits = [line for line in lines if line.get("account") == mapping.fee_account]
        credits = [line for line in lines if line.get("account") == mapping.paid_from]
        if len(debits) != 1 or len(credits) != 1:
            raise FrappeAdapterError(None, "existing network-fee Journal Entry conflicts with the fee account")
        try:
            settlement, booked = fee_entry_amounts(
                fee_units,
                smallest_unit=self._currency_smallest_unit(mapping.company_currency),
                # The rate it was booked at. The one in the settings can be another by now.
                exchange_rate=credits[0].get("exchange_rate") or mapping.source_exchange_rate,
            )
        except AccountingMappingError as exc:
            raise FrappeAdapterError(None, f"network-fee expense is invalid: {exc}") from exc
        if Decimal(str(debits[0].get("debit_in_account_currency", "0"))) != booked:
            raise FrappeAdapterError(None, "existing network-fee Journal Entry conflicts with the booked fee")
        if Decimal(str(credits[0].get("credit_in_account_currency", "0"))) != settlement:
            raise FrappeAdapterError(None, "existing network-fee Journal Entry does not credit the settlement account")

    def _currency_smallest_unit(self, currency: str) -> Decimal:
        document = self.get_document("Currency", currency)
        try:
            return Decimal(str(document.get("smallest_currency_fraction_value") or "0"))
        except (InvalidOperation, TypeError):
            return Decimal(0)

    def _submit_document(self, doc: dict, doctype: str) -> None:
        """Submit using the whole document, never a bare name.

        Frappe v15's ``frappe.client.submit`` reinstantiates whatever it receives
        (``frappe.get_doc(doc)``), so a payload of only ``doctype``/``name`` submits nothing at
        all: the document must be sent with its values, child rows and concurrency timestamp.
        Verified against a live ERPNext v15 sandbox.
        """
        name = str(doc.get("name") or "")
        if not name:
            raise FrappeAdapterError(None, f"{doctype} has no record name", uncertain=True)
        result = self._request(
            "POST",
            "/api/method/frappe.client.submit",
            json_body={"doc": {**doc, "doctype": doctype}},
        )
        submitted = result.get("message") if isinstance(result.get("message"), dict) else result.get("data")
        if isinstance(submitted, dict):
            if submitted.get("name") not in (None, name):
                raise FrappeAdapterError(None, f"submitted {doctype} response names a different record", uncertain=True)
            # Do not report a completed writeback unless ERPNext confirms the submission.
            if str(submitted.get("docstatus")) not in {"1", "1.0"}:
                raise FrappeAdapterError(None, f"ERPNext did not confirm the {doctype} submission", uncertain=True)

    def _verify_existing_entry(self, row: dict, invoice: InvoiceRecord, mapping: PaymentMapping) -> None:
        if row.get("party_type") != "Supplier" or row.get("party") != invoice.supplier_id:
            raise FrappeAdapterError(None, "existing Payment Entry reference conflicts with supplier")
        if (
            row.get("company") != mapping.company
            or row.get("paid_from") != mapping.paid_from
            or row.get("paid_to") != mapping.paid_to
            or row.get("mode_of_payment") != mapping.mode_of_payment
            or Decimal(str(row.get("source_exchange_rate", "0"))) != Decimal(mapping.source_exchange_rate)
            or Decimal(str(row.get("target_exchange_rate", "0"))) != Decimal(mapping.target_exchange_rate)
        ):
            raise FrappeAdapterError(
                None, "existing Payment Entry reference conflicts with configured accounts or rates"
            )
        refs = row.get("references") or []
        if len(refs) != 1:
            raise FrappeAdapterError(None, "existing Payment Entry has unexpected invoice references")
        reference = refs[0]
        if (
            reference.get("reference_doctype") != "Purchase Invoice"
            or reference.get("reference_name") != invoice.purchase_invoice_id
        ):
            raise FrappeAdapterError(None, "existing Payment Entry reference conflicts with invoice")

        try:
            amounts = compute_payment_entry_amounts(
                invoice.amount_units,
                source_currency=mapping.source_currency,
                target_currency=mapping.target_currency,
                company_currency=mapping.company_currency,
                source_exchange_rate=mapping.source_exchange_rate,
                target_exchange_rate=mapping.target_exchange_rate,
            )
        except AccountingMappingError as exc:
            raise FrappeAdapterError(None, f"accounting mapping is invalid: {exc}") from exc
        expected = payload_fields(amounts, invoice.purchase_invoice_id or "")
        if Decimal(str(reference.get("allocated_amount", "0"))) != Decimal(
            str(expected["references"][0]["allocated_amount"])
        ):
            raise FrappeAdapterError(None, "existing Payment Entry reference conflicts with the invoice amount")
        if Decimal(str(row.get("paid_amount", "0"))) != Decimal(str(expected["paid_amount"])):
            raise FrappeAdapterError(None, "existing Payment Entry conflicts with the expected outflow")
        if Decimal(str(row.get("received_amount", "0"))) != Decimal(str(expected["received_amount"])):
            raise FrappeAdapterError(None, "existing Payment Entry conflicts with the expected party amount")
        # The network fee is never a deduction on this document, so any deduction is a conflict: it
        # would mean something had been subtracted from the supplier's amount.
        if row.get("deductions"):
            raise FrappeAdapterError(
                None, "existing Payment Entry carries a deduction; the supplier amount may be reduced"
            )

    def _supplier(self, supplier_id: str) -> SupplierRecord:
        raw = self.get_document("Supplier", supplier_id)
        wallet = raw.get(self.settings.frappe_supplier_wallet_field)
        verified = raw.get(self.settings.frappe_supplier_wallet_verified_field) in (True, 1, "1")
        modified = str(raw.get("modified") or "unknown")
        blocked_reason = self._supplier_block_reason(raw)
        return SupplierRecord(
            id=str(raw.get("name") or supplier_id),
            name=str(raw.get("supplier_name") or raw.get("name") or supplier_id),
            approved_wallet=str(wallet) if wallet else None,
            wallet_verified=verified,
            wallet_version=modified,
            screening=ScreeningStatus.UNAVAILABLE,
            erp_supplier_id=str(raw.get("name") or supplier_id),
            payment_blocked=blocked_reason is not None,
            blocked_reason=blocked_reason,
        )

    @staticmethod
    def _supplier_block_reason(raw: dict) -> str | None:
        """Whether the accounting system itself refuses this supplier.

        Both fields are read because they mean different things and either one stops payment:
        `disabled` marks the record as retired, `on_hold` marks the relationship as suspended.
        """
        reasons = []
        if raw.get("disabled") in (True, 1, "1"):
            reasons.append("the supplier record is disabled")
        if raw.get("on_hold") in (True, 1, "1"):
            reasons.append("the supplier is on hold")
        return " and ".join(reasons) if reasons else None

    def _account_currency(self, account: str) -> str:
        if not account:
            return ""
        return str(self.get_document("Account", account).get("account_currency") or "")

    def _require_full_balance(self, invoice: InvoiceRecord) -> None:
        """Refuse to book a payment the invoice's open balance cannot absorb.

        Only called before the Payment Entry is created: afterwards the balance is zero by design.
        The money has already moved at this point, so a refusal leaves the writeback failed and
        visible for a person rather than booking an allocation ERPNext would reject or distort.
        """
        raw = self.get_document("Purchase Invoice", invoice.purchase_invoice_id or "")
        if raw.get("outstanding_amount") is None:
            raise FrappeAdapterError(None, "Purchase Invoice does not report an outstanding amount")
        if self._amount_units(raw.get("outstanding_amount")) < self._amount_units(raw.get("grand_total")):
            raise FrappeAdapterError(
                None,
                "Purchase Invoice has already been paid or credited; the open balance is below the amount paid",
                uncertain=False,
            )

    def _verify_account_mapping(
        self, invoice: InvoiceRecord, mapping: PaymentMapping, *, with_bill: bool = True
    ) -> None:
        if with_bill:
            self._verify_bill_currency(invoice, mapping)
        if mapping.invoice_currency.upper() != mapping.company_currency.upper():
            raise FrappeAdapterError(None, "the invoice currency must equal the company currency for this mapping")
        for account_name, expected_currency, role in (
            (mapping.paid_from, mapping.source_currency, "settlement"),
            (mapping.paid_to, mapping.target_currency, "payable"),
            (mapping.fee_account, mapping.fee_currency, "network-fee"),
        ):
            if not account_name:
                raise FrappeAdapterError(None, f"the {role} account is not configured")
            account = self.get_document("Account", account_name)
            if str(account.get("company") or "") != mapping.company:
                raise FrappeAdapterError(None, f"the {role} account belongs to a different company")
            if str(account.get("account_currency") or "").upper() != expected_currency.upper():
                raise FrappeAdapterError(
                    None,
                    f"the {role} account currency does not match the explicit mapping ({expected_currency} expected)",
                )
            if account.get("is_group") in (True, 1, "1"):
                raise FrappeAdapterError(None, f"the {role} account must be a ledger account")
        if not mapping.cost_center:
            raise FrappeAdapterError(None, "the cost centre for the network fee is not configured")
        cost_center = self.get_document("Cost Center", mapping.cost_center)
        if str(cost_center.get("company") or "") != mapping.company:
            raise FrappeAdapterError(None, "the cost centre belongs to a different company")
        if cost_center.get("is_group") in (True, 1, "1"):
            raise FrappeAdapterError(None, "the cost centre must be a leaf")
        if mapping.fee_currency.upper() != mapping.company_currency.upper():
            # ERPNext refuses a deduction whose account currency is not the company currency.
            raise FrappeAdapterError(None, "the network-fee account must be in the company currency")

    def _verify_bill_currency(self, invoice: InvoiceRecord, mapping: PaymentMapping) -> None:
        if invoice.currency.upper() != mapping.source_currency.upper():
            raise FrappeAdapterError(
                None,
                f"invoice currency {invoice.currency} is not the configured settlement currency "
                f"{mapping.source_currency}",
            )
        invoice_doc = self.get_document("Purchase Invoice", invoice.purchase_invoice_id or "")
        erp_currency = str(invoice_doc.get("currency") or "").upper()
        if erp_currency != mapping.invoice_currency.upper():
            raise FrappeAdapterError(
                None,
                f"Purchase Invoice currency {erp_currency} differs from the configured invoice currency "
                f"{mapping.invoice_currency}",
            )

    def _payable_status(self, raw: dict) -> str:
        """The invoice status, or OTHER COMPANY when it is not this deployment's company's bill.

        A missing company field counts as another company: the policy cannot confirm whose bill it is.
        """
        company = self.settings.frappe_company
        if company and str(raw.get("company") or "") != company:
            return "OTHER COMPANY"
        return self._invoice_status(raw)

    @staticmethod
    def _invoice_status(raw: dict) -> str:
        """Derive payable state from the authoritative docstatus; never assume SUBMITTED."""
        status = str(raw.get("status") or "").strip()
        docstatus = raw.get("docstatus")
        if docstatus is None:
            return status.upper() if status else "UNKNOWN"
        try:
            code = int(docstatus)
        except (TypeError, ValueError):
            return "UNKNOWN"
        if code == 2:
            return "CANCELLED"
        if code == 0:
            return "DRAFT"
        # The label can still read "Overdue" or "Unpaid" after a partial payment or an applied
        # credit, so the balance decides: only an untouched invoice is payable in full.
        outstanding, total = raw.get("outstanding_amount"), raw.get("grand_total")
        if outstanding is not None and total is not None:
            try:
                balance, billed = Decimal(str(outstanding)), Decimal(str(total))
            except InvalidOperation:
                return "UNKNOWN"
            if balance <= 0:
                return "PAID"
            if balance != billed:
                return "PARTLY PAID"
        return status.upper() if status else "SUBMITTED"

    def _settlement_units_from_erp(self, erp_units: int, currency: str) -> int:
        """Convert an accounting-currency amount into the settlement currency."""
        configured = (self.settings.frappe_invoice_currency or "").upper()
        if not configured or currency != configured:
            raise FrappeAdapterError(
                None,
                f"accounting document currency {currency or 'missing'} is not the configured invoice currency {configured}",
            )
        rate = self.settings.settlement_to_invoice_rate
        if rate <= 0:
            raise FrappeAdapterError(None, "the settlement-to-invoice rate must be positive")
        settlement = Decimal(erp_units) / Decimal(rate)
        if settlement != settlement.to_integral_value():
            raise FrappeAdapterError(
                None,
                "accounting amount does not convert exactly into the settlement currency at the configured rate",
            )
        return int(settlement)

    def _settlement_lines_from_erp(self, raw: dict, currency: str) -> tuple[InvoiceLine, ...]:
        lines = self._invoice_lines(raw)
        return tuple(
            InvoiceLine(
                item_code=line.item_code,
                quantity=line.quantity,
                amount_units=self._settlement_units_from_erp(line.amount_units, currency),
                purchase_order_line_id=line.purchase_order_line_id,
                receipt_line_ids=line.receipt_line_ids,
            )
            for line in lines
        )

    def _invoice_lines(self, raw: dict) -> tuple[InvoiceLine, ...]:
        return tuple(
            InvoiceLine(
                item_code=str(item.get("item_code") or item.get("item_name") or "UNKNOWN"),
                quantity=str(item.get("qty") or "0"),
                amount_units=self._amount_units(item.get("amount") or "0"),
                purchase_order_line_id=item.get("po_detail") or item.get("purchase_order_item"),
                receipt_line_ids=tuple(filter(None, [item.get("pr_detail"), item.get("purchase_receipt_item")])),
            )
            for item in (raw.get("items") or [])
        )

    def _purchase_order(self, order_id: str) -> PurchaseOrderEvidence:
        raw = self.get_document("Purchase Order", order_id)
        lines = tuple(
            PurchaseOrderLine(
                id=str(item.get("name") or item.get("item_code") or ""),
                item_code=str(item.get("item_code") or "UNKNOWN"),
                quantity=str(item.get("qty") or "0"),
                amount_units=self._amount_units(item.get("amount") or "0"),
            )
            for item in raw.get("items", [])
        )
        return PurchaseOrderEvidence(
            id=str(raw.get("name") or order_id),
            supplier_id=str(raw.get("supplier") or ""),
            status=str(raw.get("status") or ("SUBMITTED" if raw.get("docstatus") == 1 else "DRAFT")),
            lines=lines,
        )

    def _receipt(self, receipt_id: str) -> ReceiptEvidence:
        raw = self.get_document("Purchase Receipt", receipt_id)
        lines = tuple(
            ReceiptLine(
                id=str(item.get("name") or item.get("item_code") or ""),
                item_code=str(item.get("item_code") or "UNKNOWN"),
                quantity=str(item.get("qty") or "0"),
                purchase_order_line_id=item.get("purchase_order_item") or item.get("purchase_order_detail"),
            )
            for item in raw.get("items", [])
        )
        return ReceiptEvidence(
            id=str(raw.get("name") or receipt_id),
            supplier_id=str(raw.get("supplier") or ""),
            status=str(raw.get("status") or ("SUBMITTED" if raw.get("docstatus") == 1 else "DRAFT")),
            lines=lines,
        )

    @staticmethod
    def _date(value: Any) -> date:
        if not value:
            raise FrappeAdapterError(None, "required invoice date is missing")
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError as exc:
            raise FrappeAdapterError(None, "invoice date is invalid") from exc

    @staticmethod
    def _amount_units(value: Any) -> int:
        try:
            amount = Decimal(str(value))
        except Exception as exc:
            raise FrappeAdapterError(None, "invoice amount is invalid") from exc
        scaled = amount * USDC_SCALE
        if scaled != scaled.to_integral_value() or scaled < 0:
            raise FrappeAdapterError(None, "invoice amount precision is unsupported")
        return int(scaled)
