from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal
from importlib.metadata import requires
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpx
import pytest

from arc_payables.accounting import (
    AccountingMappingError,
    compute_fee_expense,
    compute_payment_entry_amounts,
    fee_entry_amounts,
    payload_fields,
)
from arc_payables.domain import PAYABLE_INVOICE_STATUSES, USDC_SCALE, InvoiceRecord
from arc_payables.frappe_adapter import FrappeAccountingConnector, FrappeAdapterError
from arc_payables.ports import PaymentMapping, Settlement
from arc_payables.settings import Settings

COMPANY = "Arc Demo Inc"
SETTLEMENT_ACCOUNT = "USDC Wallet - AD"
PAYABLE_ACCOUNT = "Accounts Payable - AD"
FEE_ACCOUNT = "Network Fees - AD"
COST_CENTER = "Main - AD"


def _mapping(**overrides) -> PaymentMapping:
    values = {
        "company": COMPANY,
        "paid_from": SETTLEMENT_ACCOUNT,
        "paid_to": PAYABLE_ACCOUNT,
        "mode_of_payment": "Arc Testnet",
        "source_currency": "USDC",
        "target_currency": "USD",
        "company_currency": "USD",
        "invoice_currency": "USD",
        "source_exchange_rate": "1",
        "target_exchange_rate": "1",
        "fee_account": FEE_ACCOUNT,
        "cost_center": COST_CENTER,
        "fee_currency": "USD",
    }
    values.update(overrides)
    return PaymentMapping(**values)


def _settings(**overrides) -> Settings:
    values = {
        "_env_file": None,
        "payment_provider": "circle",  # a real settlement unless a test says otherwise
        "frappe_url": "https://erp.example.test",
        "frappe_api_key": "not-a-real-key",
        "frappe_api_secret": "not-a-real-secret",
        "frappe_company": COMPANY,
        "frappe_paid_from_account": SETTLEMENT_ACCOUNT,
        "frappe_paid_to_account": PAYABLE_ACCOUNT,
        "frappe_mode_of_payment": "Arc Testnet",
        "frappe_settlement_currency": "USDC",
        "frappe_company_currency": "USD",
        "frappe_invoice_currency": "USD",
        "frappe_source_exchange_rate": Decimal("1"),
        "frappe_target_exchange_rate": Decimal("1"),
        "frappe_fee_account": FEE_ACCOUNT,
        "frappe_cost_center": COST_CENTER,
        "frappe_fee_currency": "USD",
    }
    values.update(overrides)
    return Settings(**values)


def _invoice(**overrides) -> InvoiceRecord:
    values = {
        "id": "local-invoice-1",
        "supplier_id": "SUP-1",
        "invoice_number": "SUP-INV-1",
        "invoice_date": date(2026, 1, 1),
        "due_date": date(2026, 1, 10),
        "amount_units": 250 * USDC_SCALE,
        "currency": "USDC",
        "invoice_payee_address": "0x1111111111111111111111111111111111111111",
        "lines": (),
        "purchase_invoice_id": "PINV-1",
    }
    values.update(overrides)
    return InvoiceRecord(**values)


def _path(request: httpx.Request) -> str:
    return unquote(request.url.path)


# --------------------------------------------------------------------------------------
# The fee is absorbed, never netted off the supplier's payment
# --------------------------------------------------------------------------------------


def test_payment_entry_settles_the_invoice_in_full():
    amounts = compute_payment_entry_amounts(
        1_000 * USDC_SCALE,
        source_currency="USDC",
        target_currency="USD",
        company_currency="USD",
        source_exchange_rate="1",
        target_exchange_rate="1",
    )
    assert amounts.supplier_amount == Decimal(1000)
    assert amounts.paid_amount == Decimal(1000)
    assert amounts.allocated_amount == Decimal(1000)
    assert amounts.received_amount == Decimal(1000)
    assert amounts.difference_amount == 0
    assert amounts.unallocated_amount == 0


def test_no_network_fee_appears_in_the_payment_entry_arithmetic():
    """The fee is not a parameter here at all: it cannot reach the supplier's amount."""
    without_fee = compute_payment_entry_amounts(
        250 * USDC_SCALE,
        source_currency="USDC",
        target_currency="USD",
        company_currency="USD",
        source_exchange_rate="1",
        target_exchange_rate="1",
    )
    # Even a 5 USDC fee leaves every figure on this document unchanged; it is booked elsewhere.
    assert without_fee.supplier_amount == Decimal(250)
    assert without_fee.allocated_amount == Decimal(250)
    assert without_fee.paid_amount == Decimal(250)
    assert without_fee.difference_amount == 0


def test_conversion_applies_to_the_invoice_and_still_balances():
    amounts = compute_payment_entry_amounts(
        100 * USDC_SCALE,
        source_currency="USDC",
        target_currency="USD",
        company_currency="USD",
        source_exchange_rate="2",
        target_exchange_rate="1",
    )
    assert amounts.supplier_amount == Decimal(100)
    assert amounts.allocated_amount == Decimal(200)
    assert amounts.paid_amount == Decimal(100)
    assert amounts.base_paid_amount == Decimal(200)
    assert amounts.base_received_amount == Decimal(200)
    assert amounts.difference_amount == 0


def test_mapping_rejects_a_payable_account_outside_the_company_currency():
    with pytest.raises(AccountingMappingError, match="must equal the company currency"):
        compute_payment_entry_amounts(
            100 * USDC_SCALE,
            source_currency="USDC",
            target_currency="USDC",
            company_currency="USD",
            source_exchange_rate="1",
            target_exchange_rate="1",
        )


def test_mapping_rejects_non_positive_rates_and_amounts():
    for kwargs, message in (
        ({"source_exchange_rate": "0"}, "positive"),
        ({"target_exchange_rate": "-1"}, "positive"),
        ({"amount_units": 0}, "positive"),
        # A rate on a payable account that is already in the company currency manufactures an
        # exchange gain/loss row, because ERPNext books base_paid - base_received as one.
        ({"target_exchange_rate": "2"}, "target rate of 1"),
    ):
        call = {
            "amount_units": 100 * USDC_SCALE,
            "source_currency": "USDC",
            "target_currency": "USD",
            "company_currency": "USD",
            "source_exchange_rate": "1",
            "target_exchange_rate": "1",
        }
        call.update(kwargs)
        with pytest.raises(AccountingMappingError, match=message):
            compute_payment_entry_amounts(**call)


def test_payload_never_carries_deductions():
    """ERPNext subtracts a deduction from what the party receives, so this document has none."""
    amounts = compute_payment_entry_amounts(
        250 * USDC_SCALE,
        source_currency="USDC",
        target_currency="USD",
        company_currency="USD",
        source_exchange_rate="1",
        target_exchange_rate="1",
    )
    payload = payload_fields(amounts, "PINV-1")
    assert "deductions" not in payload
    assert payload["paid_amount"] == 250
    assert payload["received_amount"] == 250
    assert payload["references"][0]["allocated_amount"] == 250


def test_fee_expense_rounds_up_to_the_smallest_bookable_unit():
    """A sub-unit fee cannot be written down, so it is booked up and the difference is stated."""
    amounts = compute_fee_expense(
        1,  # one micro-USDC, a thousandth of a cent
        company_currency="USD",
        source_currency="USDC",
        smallest_unit=Decimal("0.01"),
        tx_hash="0x" + "ab" * 32,
        supplier_amount_units=250 * USDC_SCALE,
    )
    assert amounts.measured_amount == Decimal("0.000001")
    assert amounts.booked_amount == Decimal("0.01")
    assert "rounded up" in amounts.remark
    assert "0.000001" in amounts.remark and "0.01" in amounts.remark
    assert "250" in amounts.remark
    assert "0x" + "ab" * 32 in amounts.remark
    # Never rounded down, whatever the fee.
    exact = compute_fee_expense(
        5_000_000,
        company_currency="USD",
        source_currency="USDC",
        smallest_unit=Decimal("0.01"),
        tx_hash="0x" + "ab" * 32,
        supplier_amount_units=250 * USDC_SCALE,
    )
    assert exact.booked_amount == Decimal("5")
    assert "rounded up" not in exact.remark


@pytest.mark.parametrize(
    ("provider", "says", "never"),
    [
        ("circle", "Circle reported", "measured"),
        ("local", "measured from this payment's transaction receipts", "Circle"),
        ("mock", "simulated, no transaction exists", "on chain"),
    ],
)
def test_the_fee_remark_says_where_the_figure_came_from(provider, says, never):
    # A fee Circle reported is not a fee measured on chain; the remark must not claim more than it has.
    fee_entries: dict[str, dict] = {}
    connector = FrappeAccountingConnector(
        _settings(payment_provider=provider),
        httpx.Client(
            transport=httpx.MockTransport(
                _payment_handler({}, {"create": 0, "submit": 0, "fee_create": 0}, fee_entries=fee_entries)
            )
        ),
    )
    connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 406_429, _mapping())
    remark = fee_entries["JV-1"]["user_remark"]
    assert says in remark
    assert never not in remark


# --------------------------------------------------------------------------------------
# Live connector behaviour
# --------------------------------------------------------------------------------------


def test_api_user_is_verified_and_administrator_is_rejected():
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(_path(request))
        return httpx.Response(200, json={"message": "Administrator"})

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(FrappeAdapterError, match="Administrator credentials"):
        connector.get_document("Supplier", "SUP-1")
    assert requested == ["/api/method/frappe.auth.get_logged_user"]


def test_discovery_asks_the_ledger_for_what_is_still_owed():
    """Discovery filters on the fact, not on a business status name that can be renamed."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = _path(request)
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if path == "/api/resource/Purchase Invoice":
            seen["filters"] = json.loads(request.url.params["filters"])
            seen["fields"] = json.loads(request.url.params["fields"])
            return httpx.Response(200, json={"data": [{"name": "ACC-PINV-1"}, {"name": "ACC-PINV-2"}]})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))

    assert connector.list_open_payables() == ["ACC-PINV-1", "ACC-PINV-2"]
    # A draft, a cancelled invoice or a settled one cannot satisfy this filter.
    assert seen["filters"] == [["docstatus", "=", 1], ["outstanding_amount", ">", 0], ["company", "=", COMPANY]]
    assert seen["fields"] == ["name", "due_date"]


class ErpList:
    """An ERPNext list that obeys the filters, order and page size it is asked for."""

    def __init__(self, names):
        self.names = set(names)
        self.pages = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if _path(request) == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        assert request.url.params["order_by"] == "name asc"
        after = next(
            (value for name, how, value in json.loads(request.url.params["filters"]) if how == ">" and name == "name"),
            "",
        )
        page = sorted(name for name in self.names if name > after)[: int(request.url.params["limit_page_length"])]
        self.pages += 1
        self.between_pages()
        row = {"customer": "C", "currency": "USD", "outstanding_amount": 1, "due_date": "2026-12-24"}
        return httpx.Response(200, json={"data": [{"name": name, **row} for name in page]})

    def between_pages(self):
        pass

    def connector(self):
        return FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(self)))


@pytest.mark.parametrize("count", [0, 199, 200, 201, 1050])
def test_every_open_bill_is_found_however_many_there_are(count):
    names = [f"ACC-PINV-{number:05}" for number in range(count)]
    erp = ErpList(names)
    assert erp.connector().list_open_payables() == names
    assert len(ErpList(names).connector().list_receivables()) == count


def test_the_bill_due_first_is_listed_first():
    due = {"ACC-PINV-1": "2027-03-01", "ACC-PINV-2": None, "ACC-PINV-3": "2026-12-26"}

    def handler(request):
        if _path(request) == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        return httpx.Response(200, json={"data": [{"name": name, "due_date": day} for name, day in due.items()]})

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    assert connector.list_open_payables() == ["ACC-PINV-3", "ACC-PINV-1", "ACC-PINV-2"]


def test_a_bill_paid_while_the_list_is_read_hides_no_other_bill():
    erp = ErpList(f"ACC-PINV-{number:05}" for number in range(450))
    erp.between_pages = lambda: erp.names.discard("ACC-PINV-00000")
    found = erp.connector().list_open_payables()
    assert set(found) == {f"ACC-PINV-{number:05}" for number in range(450)}


def test_a_list_that_repeats_a_page_is_an_error_and_not_endless():
    erp = ErpList([])

    def same_page(request):
        if _path(request) == "/api/method/frappe.auth.get_logged_user":
            return erp(request)
        return httpx.Response(200, json={"data": [{"name": f"ACC-PINV-{number:05}"} for number in range(200)]})

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(same_page)))
    with pytest.raises(FrappeAdapterError, match="reading every Purchase Invoice .the same page came twice. failed"):
        connector.list_open_payables()


def test_customer_invoices_of_another_company_are_left_out():
    """One ERPNext often holds several companies, and their income does not pay this one's bills."""
    invoices = {"SINV-1": COMPANY, "SINV-2": "Another Company"}

    def handler(request):
        if _path(request) == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        assert _path(request) == "/api/resource/Sales Invoice"
        wanted = [value for name, how, value in json.loads(request.url.params["filters"]) if name == "company"]
        row = {"customer": "C", "currency": "USD", "outstanding_amount": 1, "due_date": "2026-12-24"}
        found = [{"name": name, **row} for name, company in invoices.items() if not wanted or company in wanted]
        return httpx.Response(200, json={"data": found})

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    assert [item.external_id for item in connector.list_receivables()] == ["SINV-1"]


def test_only_what_a_customer_still_owes_is_expected():
    """A part that was paid is already in the balance, and a full credit note leaves nothing to come in."""
    row = {"customer": "C", "currency": "USD", "grand_total": 1000, "due_date": "2026-12-30", "docstatus": 1}
    invoices = [
        {**row, "name": "SINV-PART", "outstanding_amount": 100, "status": "Partly Paid"},
        {**row, "name": "SINV-CREDITED", "outstanding_amount": 0, "status": "Credit Note Issued"},
        {**row, "name": "SINV-RETURN", "outstanding_amount": -50, "status": "Return"},
        {**row, "name": "SINV-EURO", "outstanding_amount": 90, "party_account_currency": "EUR", "status": "Unpaid"},
        {**row, "name": "SINV-DRAFT", "outstanding_amount": 1000, "docstatus": 0, "status": "Draft"},
    ]
    compare = {"=": lambda a, b: a == b, ">": lambda a, b: a > b, "not in": lambda a, b: a not in b}

    def handler(request):
        if _path(request) == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        fields = json.loads(request.url.params["fields"])
        filters = [rule for rule in json.loads(request.url.params["filters"]) if rule[0] != "company"]
        found = [
            {field: invoice.get(field) for field in fields}
            for invoice in invoices
            if all(compare[how](invoice[field], value) for field, how, value in filters)
        ]
        return httpx.Response(200, json={"data": found})

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    expected = [(item.external_id, item.amount_units) for item in connector.list_receivables()]
    assert expected == [("SINV-PART", 100 * USDC_SCALE)]


def test_discovery_is_empty_while_the_connector_is_unconfigured():
    connector = FrappeAccountingConnector(_settings(frappe_api_secret=None))
    assert connector.configured is False
    assert connector.list_open_payables() == []


def _erp_invoice_doc(currency: str = "USD", grand_total: float = 250, item_amount: float = 250) -> dict:
    return {
        "name": "PINV-1",
        "supplier": "SUP-1",
        "bill_no": "SUP-INV-1",
        "bill_date": "2026-01-01",
        "posting_date": "2026-01-01",
        "due_date": "2026-01-10",
        "currency": currency,
        "grand_total": grand_total,
        "status": "Unpaid",
        "docstatus": 1,
        "items": [
            {
                "item_code": "FILTER",
                "qty": 10,
                "amount": item_amount,
                "po_detail": "POL-1",
                "purchase_order": "PO-1",
                "pr_detail": "PRL-1",
                "purchase_receipt": "PR-1",
            }
        ],
    }


def test_import_converts_the_erp_payable_into_the_settlement_amount():
    def handler(request: httpx.Request) -> httpx.Response:
        path = _path(request)
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if path == "/api/resource/Purchase Invoice/PINV-1":
            return httpx.Response(200, json={"data": _erp_invoice_doc()})
        if path == "/api/resource/Supplier/SUP-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "SUP-1",
                        "supplier_name": "Acme",
                        "custom_usdc_wallet_address": "0x1111111111111111111111111111111111111111",
                        "custom_usdc_wallet_verified": 1,
                        "modified": "2026-01-02",
                    }
                },
            )
        if path == "/api/resource/Purchase Order/PO-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "PO-1",
                        "supplier": "SUP-1",
                        "status": "Submitted",
                        "docstatus": 1,
                        "items": [{"name": "POL-1", "item_code": "FILTER", "qty": 10, "amount": 250}],
                    }
                },
            )
        if path == "/api/resource/Purchase Receipt/PR-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "PR-1",
                        "supplier": "SUP-1",
                        "status": "Completed",
                        "docstatus": 1,
                        "items": [{"name": "PRL-1", "item_code": "FILTER", "qty": 10, "purchase_order_item": "POL-1"}],
                    }
                },
            )
        if path == "/api/resource/Purchase Invoice":
            return httpx.Response(200, json={"data": [{"name": "PINV-1"}]})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    invoice, evidence = connector.import_invoice("PINV-1")
    # The ERP payable is USD 250; settlement is USDC at the configured rate of 1.
    assert invoice.currency == "USDC"
    assert invoice.amount_units == 250 * USDC_SCALE
    assert invoice.lines[0].amount_units == 250 * USDC_SCALE
    # The ERP's own record stays in accounting currency for the source-of-truth comparison.
    assert evidence.source_invoice_currency == "USD"
    assert evidence.source_invoice_amount_units == 250 * USDC_SCALE
    assert evidence.supplier and evidence.supplier.wallet_verified
    assert evidence.purchase_orders[0].lines[0].id == "POL-1"
    assert evidence.receipts[0].lines[0].purchase_order_line_id == "POL-1"
    assert evidence.duplicate_invoice_id is None


def test_import_refuses_a_rate_that_does_not_divide_exactly():
    handler_doc = _erp_invoice_doc(grand_total=100.01, item_amount=100.01)

    def handler(request: httpx.Request) -> httpx.Response:
        path = _path(request)
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if path == "/api/resource/Purchase Invoice/PINV-1":
            return httpx.Response(200, json={"data": handler_doc})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    connector = FrappeAccountingConnector(
        _settings(frappe_source_exchange_rate=Decimal("3")),
        httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(FrappeAdapterError, match="does not convert exactly"):
        connector.import_invoice("PINV-1")


def test_import_refuses_an_erp_currency_that_is_not_the_configured_invoice_currency():
    def handler(request: httpx.Request) -> httpx.Response:
        path = _path(request)
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if path == "/api/resource/Purchase Invoice/PINV-1":
            return httpx.Response(200, json={"data": _erp_invoice_doc(currency="EUR")})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(FrappeAdapterError, match="not the configured invoice currency"):
        connector.import_invoice("PINV-1")


def _payment_handler(
    entries: dict[str, dict],
    counters: dict[str, int],
    *,
    fee_entries: dict[str, dict] | None = None,
    timeout_after_create: bool = False,
    smallest_currency_fraction: float = 0.01,
    settlement_account_currency: str = "USDC",
    payable_account_currency: str = "USD",
    fee_account_currency: str = "USD",
    invoice_outstanding: float = 250,
):
    fee_entries = fee_entries if fee_entries is not None else {}
    account_currencies = {
        SETTLEMENT_ACCOUNT: settlement_account_currency,
        PAYABLE_ACCOUNT: payable_account_currency,
        FEE_ACCOUNT: fee_account_currency,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = _path(request)
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if request.method == "GET" and path == "/api/resource/Payment Entry":
            return httpx.Response(200, json={"data": [{"name": name} for name in entries]})
        if request.method == "GET" and path == "/api/resource/Journal Entry":
            return httpx.Response(200, json={"data": [{"name": name} for name in fee_entries]})
        if request.method == "PUT" and path.startswith("/api/resource/Journal Entry/"):
            entry = fee_entries[path.rsplit("/", 1)[-1]]
            entry.update(json.loads(request.content))
            return httpx.Response(200, json={"data": entry})
        if path.startswith("/api/resource/Journal Entry/"):
            return httpx.Response(200, json={"data": fee_entries[path.rsplit("/", 1)[-1]]})
        if path.startswith("/api/resource/Payment Entry/"):
            return httpx.Response(200, json={"data": entries[path.rsplit("/", 1)[-1]]})
        if path == "/api/resource/Purchase Invoice/PINV-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "PINV-1",
                        "currency": "USD",
                        "grand_total": 250,
                        "outstanding_amount": invoice_outstanding,
                    }
                },
            )
        if path.startswith("/api/resource/Cost Center/"):
            return httpx.Response(
                200, json={"data": {"name": path.rsplit("/", 1)[-1], "company": COMPANY, "is_group": 0}}
            )
        if path.startswith("/api/resource/Currency/"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": path.rsplit("/", 1)[-1],
                        "smallest_currency_fraction_value": smallest_currency_fraction,
                    }
                },
            )
        if path.startswith("/api/resource/Account/"):
            name = path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": name,
                        "company": COMPANY,
                        "account_currency": account_currencies.get(name, "USD"),
                        "is_group": 0,
                    }
                },
            )
        if request.method == "POST" and path == "/api/resource/Payment Entry":
            counters["create"] += 1
            payload = json.loads(request.content)
            entries["PE-1"] = {**payload, "name": "PE-1", "docstatus": 0, "modified": "2026-01-15 10:00:00.000000"}
            if timeout_after_create and counters["create"] == 1:
                raise httpx.ReadTimeout("response lost after commit", request=request)
            # Real Frappe returns the stored document, not just its name.
            return httpx.Response(200, json={"data": entries["PE-1"]})
        if request.method == "POST" and path == "/api/resource/Journal Entry":
            counters["fee_create"] += 1
            payload = json.loads(request.content)
            fee_entries["JV-1"] = {**payload, "name": "JV-1", "docstatus": 0, "modified": "2026-01-15 10:05:00.000000"}
            if timeout_after_create and counters["fee_create"] == 1:
                raise httpx.ReadTimeout("response lost after fee commit", request=request)
            return httpx.Response(200, json={"data": fee_entries["JV-1"]})
        if request.method == "POST" and path == "/api/method/frappe.client.submit":
            counters["submit"] += 1
            body = json.loads(request.content)["doc"]
            # Mirror the live v15 contract: a name-only payload reinstantiates an empty document
            # and submits nothing, so it must be rejected.
            required = (
                ("accounts", "user_remark") if body.get("doctype") == "Journal Entry" else ("paid_amount", "references")
            )
            if not body.get("modified") or any(not body.get(field) for field in required):
                return httpx.Response(
                    417,
                    json={
                        "_server_messages": json.dumps(
                            [json.dumps({"message": "A full document is required to submit"})]
                        )
                    },
                )
            target = fee_entries["JV-1"] if body.get("doctype") == "Journal Entry" else entries["PE-1"]
            target["docstatus"] = 1
            return httpx.Response(200, json={"message": target})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    return handler


def test_submit_sends_the_full_document_and_requires_confirmation():
    """A name-only submit silently does nothing in Frappe v15; the whole document must be sent."""
    seen: list[dict] = []
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    base = _payment_handler(entries, counters)

    def handler(request: httpx.Request) -> httpx.Response:
        response = base(request)
        if request.url.path == "/api/method/frappe.client.submit":
            seen.append(json.loads(request.content)["doc"])
        return response

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    connector.create_payment_entry(_invoice(), "0x" + "ab" * 32, _mapping())
    assert len(seen) == 1
    submitted = seen[0]
    assert submitted["doctype"] == "Payment Entry"
    assert submitted["name"] == "PE-1"
    assert submitted["paid_amount"] == 250  # exactly the supplier amount
    assert "deductions" not in submitted
    assert submitted["references"][0]["allocated_amount"] == 250
    assert submitted["modified"]  # concurrency timestamp is required


def test_unconfirmed_submission_is_not_reported_as_completed_writeback():
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    base = _payment_handler(entries, counters)

    def handler(request: httpx.Request) -> httpx.Response:
        response = base(request)
        if request.url.path == "/api/method/frappe.client.submit":
            # Server accepts the request but the document is still a draft.
            return httpx.Response(200, json={"message": {**entries["PE-1"], "docstatus": 0}})
        return response

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(FrappeAdapterError):
        connector.create_payment_entry(_invoice(), "0x" + "ab" * 32, _mapping())


def test_payment_entry_carries_exactly_the_supplier_amount():
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(), httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters)))
    )
    result = connector.create_payment_entry(_invoice(), "0x" + "ab" * 32, _mapping())
    assert result.payment_entry_id == "PE-1"
    assert result.already_existed is False
    assert counters == {"create": 1, "submit": 1, "fee_create": 0}

    payload = entries["PE-1"]
    assert payload["paid_amount"] == 250  # a number: ERPNext sums this field as-is
    assert payload["received_amount"] == 250  # party amount
    assert payload["references"][0]["allocated_amount"] == 250
    assert "deductions" not in payload
    assert payload["source_exchange_rate"] == "1"
    assert payload["target_exchange_rate"] == "1"
    assert payload["reference_no"] == "ARC-TESTNET:" + "0x" + "ab" * 32

    reused = connector.create_payment_entry(_invoice(), "0x" + "ab" * 32, _mapping())
    assert reused.already_existed is True
    assert counters == {"create": 1, "submit": 1, "fee_create": 0}


def test_a_simulated_payment_is_never_booked_as_an_arc_transaction():
    # The mock provider makes up its transaction hash. Written as "ARC-TESTNET:<hash>" it would read as
    # money paid on chain to anyone looking at the books, so it is marked as simulated instead.
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(payment_provider="mock"),
        httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters))),
    )
    tx_hash = "0x" + "ab" * 32
    connector.create_payment_entry(_invoice(), tx_hash, _mapping())
    assert entries["PE-1"]["reference_no"] == "SIMULATED:" + tx_hash
    assert connector.payment_reference(tx_hash) == "SIMULATED:" + tx_hash

    reused = connector.create_payment_entry(_invoice(), tx_hash, _mapping())
    assert reused.already_existed is True  # found again under the same reference: no second booking
    assert counters == {"create": 1, "submit": 1, "fee_create": 0}


@pytest.mark.parametrize(("provider", "simulated"), [("mock", False), ("circle", True)])
def test_a_reference_follows_the_payment_and_not_the_payment_setting(provider, simulated):
    """The payment was made with another setting and is booked later, such as after ERPNext was down."""
    entries: dict[str, dict] = {}
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(payment_provider=provider),
        httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters, fee_entries=fee_entries))),
    )
    tx_hash = "0x" + "ab" * 32
    settlement = Settlement(
        payment_id="0x01",
        transaction_hash=tx_hash,
        chain_id=5_042_002,
        amount_units=_invoice().amount_units,
        fee_units=10_000,
        settled_on=date(2026, 12, 1),
        simulated=simulated,
    )
    connector.record_payment(_invoice(), settlement)
    connector.record_fee(_invoice(), settlement)

    prefix = "SIMULATED" if simulated else "ARC-TESTNET"
    assert entries["PE-1"]["reference_no"] == f"{prefix}:{tx_hash}"
    assert fee_entries["JV-1"]["cheque_no"] == f"{prefix}-FEE:{tx_hash}"
    assert ("simulated" in fee_entries["JV-1"]["user_remark"]) == simulated


def test_network_fee_is_booked_as_its_own_expense_entry():
    entries: dict[str, dict] = {}
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters, fee_entries=fee_entries))),
    )
    result = connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 10_000, _mapping())
    assert result is not None and result.payment_entry_id == "JV-1"
    assert counters == {"create": 0, "submit": 1, "fee_create": 1}

    je = fee_entries["JV-1"]
    assert je["cheque_no"] == "ARC-TESTNET-FEE:" + "0x" + "ab" * 32
    assert je["voucher_type"] == "Journal Entry"
    assert je["company"] == COMPANY
    assert je["multi_currency"] == 1  # a USD fee account against a USDC wallet
    debit, credit = je["accounts"]
    assert debit["account"] == FEE_ACCOUNT
    assert debit["debit_in_account_currency"] == 0.01
    assert debit["cost_center"] == COST_CENTER  # ERPNext demands one on an expense row
    assert credit["account"] == SETTLEMENT_ACCOUNT
    assert credit["credit_in_account_currency"] == 0.01
    assert credit["exchange_rate"] == "1"  # the wallet is not in the company currency
    assert "0x" + "ab" * 32 in je["user_remark"]

    reused = connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 10_000, _mapping())
    assert reused is not None and reused.already_existed is True
    assert counters == {"create": 0, "submit": 1, "fee_create": 1}


@pytest.mark.parametrize("rate", ["1.35", "0.92", "0.5", "1.5", "0.0067", "147.25"])
@pytest.mark.parametrize("fee_units", [1, 3_130, 10_000, 14_900, 1_234_567])
def test_a_fee_entry_balances_after_erpnext_converted_it(rate, fee_units):
    """ERPNext multiplies the wallet's line by the rate, rounds to two decimals, and refuses unequal lines."""
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(transport=httpx.MockTransport(_payment_handler({}, counters, fee_entries=fee_entries))),
    )
    mapping = replace(_mapping(), source_exchange_rate=rate)
    connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, fee_units, mapping)

    debit, credit = fee_entries["JV-1"]["accounts"]
    fee = Decimal(fee_units) / USDC_SCALE
    wallet, cost = Decimal(str(credit["credit_in_account_currency"])), Decimal(str(debit["debit_in_account_currency"]))
    assert credit["exchange_rate"] == rate
    for rounding in (ROUND_HALF_UP, ROUND_HALF_EVEN):  # Which one ERPNext uses is a setting.
        assert (wallet * Decimal(rate)).quantize(Decimal("0.01"), rounding=rounding) == cost
    assert wallet >= fee and cost >= fee * Decimal(rate) and cost > 0
    assert f"at a rate of {rate}" in fee_entries["JV-1"]["user_remark"]

    again = connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, fee_units, mapping)
    assert again is not None and again.already_existed


def test_a_fee_is_not_booked_one_to_one_in_another_currency():
    assert fee_entry_amounts(2_000_000, smallest_unit=Decimal("0.01"), exchange_rate="1.35") == (2, Decimal("2.70"))
    assert fee_entry_amounts(2_000_000, smallest_unit=Decimal("0.01"), exchange_rate="1") == (2, 2)
    # Dinars have three decimals, and ERPNext still rounds to two.
    wallet, cost = fee_entry_amounts(3_130, smallest_unit=Decimal("0.001"), exchange_rate="0.31")
    assert (wallet, cost) == (Decimal("0.02"), Decimal("0.01"))


def _fee_connector(fee_entries, counters):
    return FrappeAccountingConnector(
        _settings(),
        httpx.Client(transport=httpx.MockTransport(_payment_handler({}, counters, fee_entries=fee_entries))),
    )


def test_a_draft_erpnext_never_submits_is_written_again():
    """What the previous version left behind at a rate other than 1: the same number on both lines."""
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = _fee_connector(fee_entries, counters)
    mapping = replace(_mapping(), source_exchange_rate="1.35")
    connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 2_000_000, mapping)
    good = fee_entries["JV-1"]["accounts"]
    old = [{**good[0], "debit_in_account_currency": 2}, good[1]]
    fee_entries["JV-1"].update(accounts=old, docstatus=0, total_debit=2, total_credit=2.7)

    result = connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 2_000_000, mapping)

    assert result is not None and result.payment_entry_id == "JV-1"
    assert fee_entries["JV-1"]["accounts"] == good
    assert counters["fee_create"] == 1 and list(fee_entries) == ["JV-1"]


def test_a_booked_fee_stays_valid_when_the_rate_setting_changes():
    fee_entries: dict[str, dict] = {}
    connector = _fee_connector(fee_entries, {"create": 0, "submit": 0, "fee_create": 0})
    for rate in ("1.35", "1.40"):
        mapping = replace(_mapping(), source_exchange_rate=rate)
        result = connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 2_000_000, mapping)
    assert result is not None and result.already_existed


@pytest.mark.parametrize(("paid_units", "booked"), [(0, True), (250 * USDC_SCALE, False)])
def test_the_fee_of_a_failed_payment_does_not_need_its_bill(paid_units, booked):
    fee_entries: dict[str, dict] = {}
    connector = _fee_connector(fee_entries, {"create": 0, "submit": 0, "fee_create": 0})
    read = connector.get_document

    def without_bill(doctype, name):
        if doctype == "Purchase Invoice":
            raise FrappeAdapterError(404, "REST request")
        return read(doctype, name)

    connector.get_document = without_bill
    with contextlib.nullcontext() if booked else pytest.raises(FrappeAdapterError):
        connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 10_000, _mapping(), paid_units=paid_units)
    assert bool(fee_entries) == booked


def test_a_simulated_fee_is_booked_under_a_simulated_reference():
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(payment_provider="mock"),
        httpx.Client(transport=httpx.MockTransport(_payment_handler({}, counters, fee_entries=fee_entries))),
    )
    connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 10_000, _mapping())
    assert fee_entries["JV-1"]["cheque_no"] == "SIMULATED-FEE:" + "0x" + "ab" * 32


def test_no_fee_means_no_expense_entry():
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(), httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters)))
    )
    assert connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 0, _mapping()) is None
    assert counters == {"create": 0, "submit": 0, "fee_create": 0}


def test_an_existing_fee_entry_for_another_amount_is_a_conflict():
    entries: dict[str, dict] = {}
    fee_entries = {
        "JV-1": {
            "name": "JV-1",
            "docstatus": 1,
            "company": COMPANY,
            "cheque_no": "ARC-TESTNET-FEE:" + "0x" + "ab" * 32,
            "accounts": [
                {"account": FEE_ACCOUNT, "debit_in_account_currency": 0.02},
                {"account": SETTLEMENT_ACCOUNT, "credit_in_account_currency": 0.02},
            ],
        }
    }
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters, fee_entries=fee_entries))),
    )
    with pytest.raises(FrappeAdapterError, match="booked fee"):
        connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 10_000, _mapping())
    assert counters["fee_create"] == 0


def test_payment_entry_timeout_after_remote_commit_reuses_existing_draft():
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters, timeout_after_create=True))),
    )
    args = (_invoice(), "0x" + "cd" * 32, _mapping())
    with pytest.raises(FrappeAdapterError) as error:
        connector.create_payment_entry(*args)
    assert error.value.uncertain
    result = connector.create_payment_entry(*args)
    assert result.payment_entry_id == "PE-1"
    assert result.already_existed is True
    assert counters == {"create": 1, "submit": 1, "fee_create": 0}


def test_payment_entry_refuses_a_settlement_account_in_the_wrong_currency():
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(
            transport=httpx.MockTransport(_payment_handler(entries, counters, settlement_account_currency="EUR"))
        ),
    )
    with pytest.raises(FrappeAdapterError, match="settlement account currency"):
        connector.create_payment_entry(_invoice(), "0x" + "ef" * 32, _mapping())
    assert counters["create"] == 0


def test_payment_entry_refuses_a_payable_account_outside_the_company_currency():
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(
            transport=httpx.MockTransport(_payment_handler(entries, counters, payable_account_currency="USDC"))
        ),
    )
    with pytest.raises(FrappeAdapterError, match="payable account currency"):
        connector.create_payment_entry(_invoice(), "0x" + "ef" * 32, _mapping())
    assert counters["create"] == 0


def test_fee_expense_refuses_a_fee_account_outside_the_company_currency():
    # A journal entry against an account in another currency needs a currency and an exchange rate,
    # which this mapping deliberately does not carry, so it is refused by settings and by the check.
    assert not _settings(frappe_fee_currency="USDC").frappe_accounting_ready
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters, fee_account_currency="USDC"))),
    )
    with pytest.raises(FrappeAdapterError, match="network-fee account currency"):
        connector.create_fee_expense(_invoice(), "0x" + "77" * 32, 10_000, _mapping())
    assert counters["fee_create"] == 0


def test_live_payment_entry_requires_every_mapping_value():
    assert _settings().frappe_accounting_ready
    assert not _settings(frappe_fee_currency=None).frappe_accounting_ready
    assert not _settings(frappe_source_exchange_rate=None).frappe_accounting_ready
    assert not _settings(frappe_source_exchange_rate=Decimal("0")).frappe_accounting_ready
    # A payable, invoice or fee currency outside the company currency is not usable.
    assert not _settings(frappe_company_currency="EUR").frappe_accounting_ready


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"docstatus": 1, "status": "Unpaid"}, "UNPAID"),
        ({"docstatus": 1}, "SUBMITTED"),
        ({"docstatus": 0, "status": "Draft"}, "DRAFT"),
        ({"docstatus": 2, "status": "Cancelled"}, "CANCELLED"),
        ({"status": "Unpaid"}, "UNPAID"),
        ({}, "UNKNOWN"),
        ({"docstatus": "not-a-number", "status": "Unpaid"}, "UNKNOWN"),
    ],
)
def test_erp_invoice_status_is_derived_from_docstatus_and_fails_closed(raw, expected):
    assert FrappeAccountingConnector._invoice_status(raw) == expected


def test_status_follows_the_open_balance_not_only_the_label():
    def raw(status, outstanding):
        return {"docstatus": 1, "status": status, "grand_total": 250, "outstanding_amount": outstanding}

    assert FrappeAccountingConnector._invoice_status(raw("Unpaid", 250)) == "UNPAID"
    # ERPNext keeps the label "Overdue" after a partial payment or an applied credit.
    assert FrappeAccountingConnector._invoice_status(raw("Overdue", 100)) == "PARTLY PAID"
    assert FrappeAccountingConnector._invoice_status(raw("Partly Paid", 100)) == "PARTLY PAID"
    assert FrappeAccountingConnector._invoice_status(raw("Unpaid", 0)) == "PAID"
    assert FrappeAccountingConnector._invoice_status(raw("Unpaid", "not-a-number")) == "UNKNOWN"
    for status in ("PARTLY PAID", "PAID"):
        assert status not in PAYABLE_INVOICE_STATUSES


def test_entries_are_booked_on_the_day_the_money_moved_not_the_day_of_the_retry():
    entries: dict[str, dict] = {}
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    handler = _payment_handler(entries, counters, fee_entries=fee_entries)
    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    settled = date(2026, 10, 1)
    connector.create_payment_entry(_invoice(), "0x" + "ab" * 32, _mapping(), settled)
    connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 10_247, _mapping(), settled)
    assert entries["PE-1"]["posting_date"] == "2026-10-01"
    assert entries["PE-1"]["reference_date"] == "2026-10-01"
    assert fee_entries["JV-1"]["posting_date"] == "2026-10-01"


@pytest.mark.parametrize(
    "zone,booked",
    [("Asia/Tokyo", "2026-11-01"), ("US/Eastern", "2026-10-31"), (" ", "2026-10-30"), (None, "2026-10-30")],
)
def test_entries_are_booked_on_the_day_in_the_configured_time_zone(zone, booked):
    """The site's day decides the period. Without the setting this server's day, `settled_on`, is used."""
    entries: dict[str, dict] = {}
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    handler = _payment_handler(entries, counters, fee_entries=fee_entries)
    connector = FrappeAccountingConnector(
        _settings(frappe_time_zone=zone), httpx.Client(transport=httpx.MockTransport(handler))
    )
    settlement = Settlement(
        payment_id="0x" + "01" * 32,
        transaction_hash="0x" + "ab" * 32,
        chain_id=5042002,
        amount_units=250 * USDC_SCALE,
        fee_units=10_247,
        settled_on=date(2026, 10, 30),
        simulated=False,
        settled_at=datetime(2026, 10, 31, 20, tzinfo=UTC),
    )

    connector.record_payment(_invoice(), settlement)
    connector.record_fee(_invoice(), settlement)

    assert entries["PE-1"]["posting_date"] == booked
    assert fee_entries["JV-1"]["posting_date"] == booked


@pytest.mark.parametrize("name", ["Etc/GMT+12", "Etc/GMT-14"])
def test_the_sites_own_today_is_the_latest_booking_day(name):
    connector = FrappeAccountingConnector(_settings(frappe_time_zone=name))
    today = datetime.now(ZoneInfo(name)).date().isoformat()
    assert connector._ledger_day(None, datetime(2999, 1, 1, tzinfo=UTC)) == today


@pytest.mark.parametrize("name", ["Not/AZone", "../etc/passwd", "Berlin"])
def test_an_unknown_time_zone_stops_the_start_instead_of_an_entry(name):
    with pytest.raises(ValueError, match="FRAPPE_TIME_ZONE"):
        _settings(frappe_time_zone=name)


def test_old_zone_names_resolve_without_the_systems_zone_files():
    """The container's system files leave out names such as US/Eastern, which ERPNext sites still use."""
    import zoneinfo

    assert any(line.startswith("tzdata") for line in requires("arc-payables") or [])
    zoneinfo.reset_tzpath(to=[])
    try:
        assert zoneinfo.ZoneInfo.no_cache("US/Eastern").key == "US/Eastern"
    finally:
        zoneinfo.reset_tzpath()


def test_a_settlement_date_in_the_future_is_never_posted():
    assert FrappeAccountingConnector._booking_date(date(2999, 1, 1)) == date.today().isoformat()
    assert FrappeAccountingConnector._booking_date(None) == date.today().isoformat()


def test_payment_entry_is_refused_when_the_invoice_balance_is_below_the_payment():
    entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    handler = _payment_handler(entries, counters, invoice_outstanding=100)
    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(FrappeAdapterError, match="already been paid or credited") as raised:
        connector.create_payment_entry(_invoice(), "0x" + "ab" * 32, _mapping())
    assert counters == {"create": 0, "submit": 0, "fee_create": 0}
    assert raised.value.uncertain is False


def test_invoice_without_linked_purchase_invoice_cannot_claim_payable_state():
    def handler(request: httpx.Request) -> httpx.Response:
        path = _path(request)
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if path == "/api/resource/Supplier/SUP-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "SUP-1",
                        "custom_usdc_wallet_address": "0x1111111111111111111111111111111111111111",
                        "custom_usdc_wallet_verified": 1,
                    }
                },
            )
        if path == "/api/resource/Purchase Invoice":
            return httpx.Response(200, json={"data": []})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    connector = FrappeAccountingConnector(_settings(), httpx.Client(transport=httpx.MockTransport(handler)))
    unlinked = _invoice(purchase_invoice_id=None)
    evidence = connector.get_invoice_evidence(unlinked)
    assert evidence.invoice_status == "UNVERIFIED"
    assert evidence.source_invoice_id is None


def test_fee_expense_declares_multi_currency_only_when_the_accounts_differ_in_currency():
    """ERPNext refuses a journal entry that spans currencies unless the entry says it does."""
    entries: dict[str, dict] = {}
    fee_entries: dict[str, dict] = {}
    counters = {"create": 0, "submit": 0, "fee_create": 0}
    connector = FrappeAccountingConnector(
        _settings(),
        httpx.Client(transport=httpx.MockTransport(_payment_handler(entries, counters, fee_entries=fee_entries))),
    )
    connector.create_fee_expense(_invoice(), "0x" + "ab" * 32, 10_000, _mapping())
    assert fee_entries["JV-1"]["multi_currency"] == 1
    assert fee_entries["JV-1"]["cheque_date"]  # a reference number needs its date

    # A company settling in its own currency has nothing to declare.
    same_currency = _mapping(source_currency="USD")
    entries.clear()
    fee_entries.clear()
    connector = FrappeAccountingConnector(
        _settings(frappe_settlement_currency="USD"),
        httpx.Client(
            transport=httpx.MockTransport(
                _payment_handler(entries, counters, fee_entries=fee_entries, settlement_account_currency="USD")
            )
        ),
    )
    connector.create_fee_expense(_invoice(currency="USD"), "0x" + "cd" * 32, 10_000, same_currency)
    assert "multi_currency" not in fee_entries["JV-1"]


def _company_handler(company: str | None, seen: dict | None = None):
    doc = _erp_invoice_doc()
    if company is None:
        doc.pop("company", None)
    else:
        doc["company"] = company

    def handler(request: httpx.Request) -> httpx.Response:
        path = _path(request)
        if path == "/api/method/frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if path == "/api/resource/Purchase Invoice/PINV-1":
            return httpx.Response(200, json={"data": doc})
        if path == "/api/resource/Supplier/SUP-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "SUP-1",
                        "supplier_name": "Acme",
                        "custom_usdc_wallet_address": "0x1111111111111111111111111111111111111111",
                        "custom_usdc_wallet_verified": 1,
                        "modified": "2026-01-02",
                    }
                },
            )
        if path == "/api/resource/Purchase Order/PO-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "PO-1",
                        "supplier": "SUP-1",
                        "status": "Submitted",
                        "docstatus": 1,
                        "items": [{"name": "POL-1", "item_code": "FILTER", "qty": 10, "amount": 250}],
                    }
                },
            )
        if path == "/api/resource/Purchase Receipt/PR-1":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "name": "PR-1",
                        "supplier": "SUP-1",
                        "status": "Completed",
                        "docstatus": 1,
                        "items": [{"name": "PRL-1", "item_code": "FILTER", "qty": 10, "purchase_order_item": "POL-1"}],
                    }
                },
            )
        if path == "/api/resource/Purchase Invoice":
            if seen is not None:
                seen["filters"] = json.loads(request.url.params["filters"])
            return httpx.Response(200, json={"data": [{"name": "PINV-1"}]})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    return handler


def test_discovery_only_lists_the_configured_companys_payables():
    """One ERPNext site can hold several companies; this deployment pays for exactly one."""
    seen: dict = {}
    connector = FrappeAccountingConnector(
        _settings(), httpx.Client(transport=httpx.MockTransport(_company_handler(COMPANY, seen)))
    )

    connector.list_open_payables()

    assert ["company", "=", COMPANY] in seen["filters"]


@pytest.mark.parametrize("company", ["Another Company Ltd", None])
def test_an_invoice_of_another_company_is_not_payable(company):
    connector = FrappeAccountingConnector(
        _settings(), httpx.Client(transport=httpx.MockTransport(_company_handler(company)))
    )
    invoice, _ = connector.import_invoice("PINV-1")

    evidence = connector.get_invoice_evidence(invoice)

    assert evidence.invoice_status == "OTHER COMPANY"
    assert evidence.invoice_status not in PAYABLE_INVOICE_STATUSES


def test_an_invoice_of_the_configured_company_keeps_its_status():
    connector = FrappeAccountingConnector(
        _settings(), httpx.Client(transport=httpx.MockTransport(_company_handler(COMPANY)))
    )
    invoice, _ = connector.import_invoice("PINV-1")

    assert connector.get_invoice_evidence(invoice).invoice_status == "UNPAID"


def test_a_settlement_is_referenced_by_its_own_chain_not_the_configured_network():
    """The reference names the network the payment was signed for, whatever the deployment says now."""
    from mainnet_settings import MAINNET

    from arc_payables.domain import ARC_TESTNET_CHAIN_ID

    mainnet = FrappeAccountingConnector(_settings(**MAINNET))
    assert mainnet.payment_reference("0xab", ARC_TESTNET_CHAIN_ID) == "ARC-TESTNET:0xab"
    assert mainnet.fee_reference("0xab", ARC_TESTNET_CHAIN_ID) == "ARC-TESTNET-FEE:0xab"
    assert mainnet.payment_reference("0xab") == "ARC:0xab"


def test_the_connector_owns_its_mapping_and_reports_what_blocks_writeback():
    ready = FrappeAccountingConnector(_settings())
    assert ready.writeback_blocker() is None
    assert ready.mapping().company == COMPANY and ready.mapping().fee_account == FEE_ACCOUNT
    assert (
        FrappeAccountingConnector(_settings(frappe_company=None)).writeback_blocker() == "ACCOUNTING_MAPPING_INCOMPLETE"
    )


class ErpBills:
    """An ERPNext with bills of one supplier, which answers a list request by its filters."""

    def __init__(self, *bills: dict):
        self.bills = {bill["name"]: bill for bill in bills}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = _path(request)
        name = path.rsplit("/", 1)[-1]
        if name == "frappe.auth.get_logged_user":
            return httpx.Response(200, json={"message": "ap-agent@example.test"})
        if path == "/api/resource/Purchase Invoice":
            filters = json.loads(request.url.params["filters"])
            compare = {"=": lambda a, b: a == b, "!=": lambda a, b: a != b}
            found = [
                {"name": bill["name"]}
                for bill in self.bills.values()
                if all(compare[how](bill.get(field), value) for field, how, value in filters)
            ]
            return httpx.Response(200, json={"data": found})
        if path.startswith("/api/resource/Purchase Invoice/"):
            return httpx.Response(200, json={"data": self.bills[name]})
        assert path == "/api/resource/Supplier/SUP-1"
        wallet = {"custom_usdc_wallet_address": "0x" + "1" * 40, "custom_usdc_wallet_verified": 1}
        return httpx.Response(200, json={"data": {"name": "SUP-1", "supplier_name": "Acme", **wallet}})

    def connector(self, **settings) -> FrappeAccountingConnector:
        return FrappeAccountingConnector(_settings(**settings), httpx.Client(transport=httpx.MockTransport(self)))

    def correct(self, name: str, new_name: str, **changed) -> None:
        """What Cancel and Amend do in ERPNext."""
        self.bills[name].update(docstatus=2, status="Cancelled")
        self.bills[new_name] = {**_bill(new_name, amended_from=name), **changed}


def _bill(name: str, amount: int = 250, **changed) -> dict:
    items = [{"item_code": "FILTER", "qty": 1, "amount": amount}]
    doc = _erp_invoice_doc(grand_total=amount)
    return {**doc, "name": name, "company": COMPANY, "outstanding_amount": amount, "items": items, **changed}


@pytest.mark.parametrize(("docstatus", "duplicate"), [(2, None), (1, "PINV-1"), (0, "PINV-1")])
def test_only_a_bill_that_is_not_cancelled_is_a_duplicate(docstatus, duplicate):
    erp = ErpBills(_bill("PINV-1", docstatus=docstatus), _bill("PINV-1-1", amended_from="PINV-1"))
    connector = erp.connector()

    invoice, evidence = connector.import_invoice("PINV-1-1")

    assert evidence.duplicate_invoice_id == duplicate
    assert connector.get_invoice_evidence(invoice).duplicate_invoice_id == duplicate


def test_an_unlinked_invoice_finds_no_cancelled_bill_with_its_number():
    connector = ErpBills(_bill("PINV-1", docstatus=2)).connector()

    assert connector.get_invoice_evidence(_invoice(purchase_invoice_id=None)).duplicate_invoice_id is None


def test_an_imported_invoice_moves_on_to_the_corrected_bill(runtime):
    from arc_payables.service import WorkflowError

    workflow, store = runtime["workflow"], runtime["store"]
    erp = ErpBills(_bill("PINV-1"))
    workflow.accounting = erp.connector()
    first, _ = workflow.import_invoice("PINV-1", "first")
    erp.bills["PINV-1"].update(docstatus=2, status="Cancelled")
    erp.bills["PINV-1-1"] = _bill("PINV-1-1", 240, amended_from="PINV-1")

    second, created = workflow.import_invoice("PINV-1-1", "second")

    assert (second.id, created) == (first.id, False)
    assert (second.purchase_invoice_id, second.amount_units) == ("PINV-1-1", 240 * USDC_SCALE)
    failed = {check["code"] for check in store.get_decision(first.id)["policy_checks"] if not check["passed"]}
    assert not failed & {"duplicate_invoice", "invoice_payable", "accounting_invoice_match"}
    # A bill with the same number that corrects nothing is still a conflict.
    erp.bills["PINV-9"] = _bill("PINV-9", 230)
    with pytest.raises(WorkflowError) as refused:
        workflow.import_invoice("PINV-9", "third")
    assert refused.value.code == "duplicate_or_idempotency_conflict"


def test_a_rejected_invoice_does_not_move_on_to_the_corrected_bill(runtime):
    from arc_payables.service import WorkflowError

    workflow = runtime["workflow"]
    erp = ErpBills(_bill("PINV-1"))
    workflow.accounting = erp.connector()
    first, _ = workflow.import_invoice("PINV-1", "first")
    workflow.evaluate(first.id)
    assert workflow.get_invoice(first.id)["decision"]["action"] == "ESCALATE"
    workflow.approve(first.id, {"reviewer": "R", "approved": False, "note": "Wrong price", "acknowledged_checks": []})
    erp.bills["PINV-1"].update(docstatus=2, status="Cancelled")
    erp.bills["PINV-1-1"] = _bill("PINV-1-1", 240, amended_from="PINV-1")

    with pytest.raises(WorkflowError) as refused:
        workflow.import_invoice("PINV-1-1", "second")

    assert refused.value.code == "rejected_by_reviewer"
    assert workflow.store.get_invoice(first.id).purchase_invoice_id == "PINV-1"


def test_a_bill_corrected_twice_still_finds_its_invoice(runtime):
    workflow = runtime["workflow"]
    erp = ErpBills(_bill("PINV-1"))
    workflow.accounting = erp.connector()
    first, _ = workflow.import_invoice("PINV-1", "first")
    # The first correction had another mistake: a currency the app cannot convert.
    erp.correct("PINV-1", "PINV-1-1", currency="JPY")
    erp.correct("PINV-1-1", "PINV-1-2")

    second, created = workflow.import_invoice("PINV-1-2", "second")

    assert (second.id, created, second.purchase_invoice_id) == (first.id, False, "PINV-1-2")


def test_the_fee_entry_names_what_the_supplier_got(monkeypatch):
    """The invoice can name another amount by now, when a person booked the payment by hand."""
    connector = FrappeAccountingConnector(_settings())
    settlement = Settlement(
        payment_id="p",
        transaction_hash="0x" + "ab" * 32,
        chain_id=5042002,
        amount_units=100 * USDC_SCALE,
        fee_units=10_000,
        settled_on=date(2026, 12, 1),
        settled_at=None,
        simulated=False,
    )
    posted = []
    monkeypatch.setattr(connector, "find_fee_expense", lambda _reference: None)
    monkeypatch.setattr(connector, "_verify_account_mapping", lambda *_, **_k: None)
    monkeypatch.setattr(connector, "_currency_smallest_unit", lambda _currency: Decimal("0.01"))
    monkeypatch.setattr(connector, "_account_currency", lambda _account: "USD")
    monkeypatch.setattr(connector, "_submit_document", lambda *_: None)
    monkeypatch.setattr(
        connector, "_request", lambda *_a, json_body=None, **_k: posted.append(json_body) or {"data": {"name": "JV-1"}}
    )

    connector.record_fee(_invoice(amount_units=120 * USDC_SCALE), settlement)

    assert "exactly 100" in str(posted[0]) and "120" not in str(posted[0])


def test_bills_that_name_each_other_do_not_loop(runtime):
    from arc_payables.service import WorkflowError

    workflow = runtime["workflow"]
    erp = ErpBills(_bill("PINV-1"))
    workflow.accounting = erp.connector()
    workflow.import_invoice("PINV-1", "first")
    erp.bills["PINV-8"] = _bill("PINV-8", amended_from="PINV-9")
    erp.bills["PINV-9"] = _bill("PINV-9", amended_from="PINV-8")

    with pytest.raises(WorkflowError) as refused:
        workflow.import_invoice("PINV-9", "second")
    assert refused.value.code == "duplicate_or_idempotency_conflict"


@pytest.mark.parametrize(
    ("changed", "expected"),
    [({}, "new"), ({"invoice_payee_address": "0x" + "3" * 40}, "kept"), ({"source_document_hash": "ab" * 32}, "kept")],
)
def test_the_wallet_on_a_corrected_bill_replaces_only_one_read_from_the_old_bill(runtime, changed, expected):
    from dataclasses import replace

    workflow, store = runtime["workflow"], runtime["store"]
    old, new = "0x" + "2" * 40, "0x" + "1" * 40
    erp = ErpBills(_bill("PINV-1", pay_to=old))
    workflow.accounting = erp.connector(frappe_invoice_payee_field="pay_to")
    first, _ = workflow.import_invoice("PINV-1", "first")
    assert first.invoice_payee_address == old
    store.update_invoice_record(replace(first, **changed), "TEST_SETUP", {})
    erp.correct("PINV-1", "PINV-1-1", pay_to=new)

    second, _ = workflow.import_invoice("PINV-1-1", "second")

    assert second.purchase_invoice_id == "PINV-1-1"
    assert second.invoice_payee_address == (new if expected == "new" else changed.get("invoice_payee_address", old))
