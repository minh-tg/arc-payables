"""The settlement log and the report an operator reads months later.

The question this answers is "what happened to this payment, and if it failed, why". So the tests are
about the verdict being right in every state the workflow can reach, about finding the record from
whatever identifier an operator happens to hold, and about the report never handing back the
material that could re-authorize a payment.
"""

from __future__ import annotations

import csv
import io
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from test_worker import _extra_eligible_invoice

from arc_payables.audit_log import (
    FAILED,
    MAX_ROWS,
    NOT_ATTEMPTED,
    SETTLED,
    SETTLED_NOT_RECORDED,
    UNCONFIRMED,
    list_payments,
    payment_report,
    verify_payment,
)
from arc_payables.domain import PaymentStatus, PaymentSubmission, WorkflowState
from arc_payables.dossier import build_document
from arc_payables.settings import Settings


def _client(runtime) -> TestClient:
    from arc_payables.api import create_app

    settings = Settings(_env_file=None, database_path=runtime["settings"].database_path, api_key="log-key")
    app = create_app(
        settings=settings,
        store=runtime["store"],
        accounting=runtime["accounting"],
        payment_provider=runtime["payment"],
    )
    return TestClient(app)


def _settle(runtime, invoice_id: str, *, fee_units: int = 10_000) -> None:
    """Settle one invoice through the mock, with a measured fee so the fee entry exists."""
    runtime["payment"].fee_units = fee_units
    runtime["workflow"].evaluate(invoice_id)
    runtime["workflow"].submit_payment(invoice_id)


def _set_payment(runtime, invoice_id: str, updates: dict, state: str) -> None:
    runtime["store"].update_payment(invoice_id, updates, state, "TEST_SETUP")


def test_a_recheck_compares_the_settlement_stage_not_the_total(runtime):
    """A multi-operation payment must not be reported as a fee disagreement.

    The booked fee is the total cost of every on-chain operation, while a provider answering an
    inspection names the one operation it was asked about. Comparing the two directly marked every
    real multi-operation payment as a mismatch - a false alarm on the screen that exists to confirm
    the books independently, and an invitation to "correct" the ledger down to the smaller figure.
    """
    runtime["payment"].approve_fee_units = 1995
    _settle(runtime, runtime["legitimate_id"], fee_units=3130)
    payment = runtime["store"].get_payment(runtime["legitimate_id"])
    assert payment["fee_units"] == 3130 + 1995
    assert payment["fee_breakdown"] == {"approve": 1995, "guard": 3130}

    outcome = verify_payment(runtime["workflow"], runtime["legitimate_id"])
    assert outcome["fee_units_recorded"] == 3130 + 1995  # what we booked: every operation
    assert outcome["fee_stage_compared"] == "guard"
    assert outcome["fee_units_recorded_for_stage"] == 3130  # our figure for that operation
    assert outcome["fee_units_reported_now"] == 3130  # the provider's figure for it
    assert outcome["fee_agrees"] is True


def test_a_settlement_fee_that_really_disagrees_is_still_reported(runtime):
    """The comparison must keep working: comparing scopes must not mean comparing nothing."""
    runtime["payment"].approve_fee_units = 1995
    _settle(runtime, runtime["legitimate_id"], fee_units=3130)
    runtime["payment"].fee_units = 9999  # the provider now reports a different settlement cost

    outcome = verify_payment(runtime["workflow"], runtime["legitimate_id"])
    assert outcome["fee_units_recorded_for_stage"] == 3130
    assert outcome["fee_units_reported_now"] == 9999
    assert outcome["fee_agrees"] is False


def test_a_record_whose_total_contradicts_its_stages_is_reported_as_inconsistent(runtime):
    """An edited-total record is a finding in its own right, not a verdict on the provider."""
    runtime["payment"].approve_fee_units = 1995
    _settle(runtime, runtime["legitimate_id"], fee_units=3130)
    # The total is cut without touching the stages it is supposed to sum.
    _set_payment(runtime, runtime["legitimate_id"], {"fee_units": 999}, WorkflowState.ERP_RECORDED.value)

    outcome = verify_payment(runtime["workflow"], runtime["legitimate_id"])
    assert outcome["fee_record_is_consistent"] is False
    assert outcome["fee_units_recorded_for_stage"] == 3130
    assert outcome["fee_agrees"] is True  # the settlement stage still matches the provider


def test_a_record_without_a_breakdown_is_compared_on_its_single_figure(runtime):
    """Legacy records hold one figure, which is the settlement operation's cost."""
    _settle(runtime, runtime["legitimate_id"], fee_units=10_000)
    _set_payment(runtime, runtime["legitimate_id"], {"fee_breakdown": None}, WorkflowState.ERP_RECORDED.value)

    outcome = verify_payment(runtime["workflow"], runtime["legitimate_id"])
    assert outcome["fee_units_recorded"] == 10_000
    assert outcome["fee_units_recorded_for_stage"] == 10_000
    assert outcome["fee_agrees"] is True


# --------------------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------------------


def test_a_successful_payment_says_so_and_names_both_ledger_entries(runtime):
    _settle(runtime, runtime["legitimate_id"])

    report = payment_report(runtime["workflow"], runtime["legitimate_id"])

    assert report["outcome"]["code"] == SETTLED
    assert report["outcome"]["success"] is True
    assert report["ledger"]["payment_entry"]
    assert report["ledger"]["fee_entry"]
    assert report["settlement"]["transaction_hash"].startswith("0x")
    # The mock provider settles nothing on chain, so its hash must not link to an explorer page.
    assert report["settlement"]["simulated"] is True
    assert report["settlement"]["explorer_url"] is None
    assert report["audit"]["ok"] is True


def test_a_mock_settlement_is_marked_simulated_without_an_explorer_link(runtime):
    _settle(runtime, runtime["legitimate_id"])

    report = payment_report(runtime["workflow"], runtime["legitimate_id"])
    assert report["settlement"]["simulated"] is True
    assert report["settlement"]["explorer_url"] is None
    assert report["settlement"]["transaction_hash"].startswith("0x")

    row = next(
        item
        for item in list_payments(runtime["workflow"])["payments"]
        if item["invoice_id"] == runtime["legitimate_id"]
    )
    assert row["simulated"] is True and row["explorer_url"] is None


def test_attention_payment_rows_include_the_simulated_flag(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _set_payment(
        runtime,
        runtime["legitimate_id"],
        {"confirmation_status": "PENDING"},
        WorkflowState.NEEDS_RECONCILIATION.value,
    )

    response = _client(runtime).get("/attention", headers={"X-API-Key": "log-key"})
    assert response.status_code == 200
    row = next(payment for item in response.json()["items"] for payment in item.get("detail", {}).get("payments", []))
    assert row["simulated"] is True


def _marks(runtime) -> list[tuple[bool, bool]]:
    """Whether each place calls the payment simulated, and whether it links to a transaction."""
    workflow, invoice_id = runtime["workflow"], runtime["legitimate_id"]
    report = payment_report(workflow, invoice_id)["settlement"]
    row = next(item for item in list_payments(workflow)["payments"] if item["invoice_id"] == invoice_id)
    marks = [(place["simulated"], bool(place["explorer_url"])) for place in (report, row)]
    invoice = workflow.get_invoice(invoice_id)["payment"]["simulated"]
    dossier = build_document(workflow.store, workflow.store.get_invoice(invoice_id))["payment"]
    return [*marks, (invoice, not invoice), (dossier["simulated"], bool(dossier["network"]))]


@pytest.mark.parametrize("provider", ["mock", "local", "circle"])
def test_a_payment_stays_what_it_was_when_the_settings_change(runtime, provider):
    """A test database can be opened with another payment provider later. Old payments must not change with it."""
    _settle(runtime, runtime["legitimate_id"])
    runtime["workflow"].settings.payment_provider = provider
    assert _marks(runtime) == [(True, False)] * 4

    permit = runtime["store"].get_payment(runtime["legitimate_id"])["permit"]
    real = {**permit, "guard_address": "0x6200109Fc1cf41Ff68Fbd7B01A71cfc68FC5b951"}
    _set_payment(runtime, runtime["legitimate_id"], {"permit": real}, WorkflowState.ERP_RECORDED.value)
    assert _marks(runtime) == [(False, True)] * 4


def test_money_that_moved_without_a_ledger_entry_is_not_reported_as_success(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _set_payment(
        runtime,
        runtime["legitimate_id"],
        {"erp_status": "DISABLED", "erp_error_code": "NETWORK_FEE_UNAVAILABLE"},
        WorkflowState.ERP_PENDING.value,
    )

    report = payment_report(runtime["workflow"], runtime["legitimate_id"])

    assert report["outcome"]["code"] == SETTLED_NOT_RECORDED
    assert report["outcome"]["success"] is False
    assert report["ledger"]["error_code"] == "NETWORK_FEE_UNAVAILABLE"
    assert "not in the accounting system yet" in report["outcome"]["summary"]


def test_an_uncertain_settlement_says_reconcile_and_never_resend(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _set_payment(
        runtime,
        runtime["legitimate_id"],
        {"confirmation_status": "UNCERTAIN"},
        WorkflowState.NEEDS_RECONCILIATION.value,
    )

    report = payment_report(runtime["workflow"], runtime["legitimate_id"])

    assert report["outcome"]["code"] == UNCONFIRMED
    assert "do not send it again" in report["outcome"]["summary"]


def test_a_confirmation_without_a_transaction_hash_is_unclear_and_not_failed(runtime, monkeypatch):
    without_hash = PaymentSubmission(PaymentStatus.CONFIRMED, provider_transaction_id="tx-1")
    monkeypatch.setattr(runtime["payment"], "submit_authorized", lambda *_, **__: without_hash)
    _settle(runtime, runtime["legitimate_id"])

    log = list_payments(runtime["workflow"])

    assert log["payments"][0]["confirmation_status"] == "HASH_MISSING"
    assert log["payments"][0]["outcome"]["code"] == UNCONFIRMED
    assert "do not send it again" in log["payments"][0]["outcome"]["summary"]
    assert (log["totals"]["unconfirmed"], log["totals"]["failed"]) == (1, 0)


def test_a_failed_payment_reports_the_failure_code(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _set_payment(
        runtime,
        runtime["legitimate_id"],
        {"confirmation_status": "FAILED", "failure_code": "GUARD_PER_PAYMENT_CAP_EXCEEDED"},
        WorkflowState.FAILED.value,
    )

    report = payment_report(runtime["workflow"], runtime["legitimate_id"])

    assert report["outcome"]["code"] == FAILED
    assert report["outcome"]["reason"] == "GUARD_PER_PAYMENT_CAP_EXCEEDED"


def test_an_invoice_nothing_happened_to_is_reported_as_not_attempted(runtime):
    report = payment_report(runtime["workflow"], runtime["suspicious_id"])

    assert report["outcome"]["code"] == NOT_ATTEMPTED
    assert report["settlement"]["transaction_hash"] is None
    assert report["authorization"]["authorized"] is False


# --------------------------------------------------------------------------------------
# Finding the record
# --------------------------------------------------------------------------------------


def test_the_report_is_reachable_from_any_identifier_an_operator_holds(runtime):
    _settle(runtime, runtime["legitimate_id"])
    stored = runtime["store"].get_payment(runtime["legitimate_id"])

    for reference, expected in (
        (runtime["legitimate_id"], "invoice_id"),
        (stored["transaction_hash"], "transaction_hash"),
        (stored["transaction_hash"].upper(), "transaction_hash"),
        (stored["payment_id"], "payment_id"),
        (stored["permit"]["payment_id"], "payment_id"),
    ):
        report = payment_report(runtime["workflow"], reference)
        assert report["reference"]["matched_by"] == expected, reference
        assert report["invoice"]["id"] == runtime["legitimate_id"], reference


def _renumber(runtime, **numbers: str) -> None:
    with closing(sqlite3.connect(runtime["settings"].database_path)) as connection, connection:
        for name, number in numbers.items():
            connection.execute(
                "UPDATE invoices SET data_json=json_set(data_json,'$.invoice_number',?) WHERE id=?",
                (number, runtime[f"{name}_id"]),
            )


def test_an_invoice_number_with_a_slash_opens_its_payment(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _renumber(runtime, legitimate="RE/2026/7")
    client = _client(runtime)
    key = {"X-API-Key": "log-key"}

    for path in ("/payments/RE%2F2026%2F7", "/payments/RE/2026/7"):
        response = client.get(path, headers=key)
        assert response.status_code == 200, path
        assert response.json()["invoice"]["id"] == runtime["legitimate_id"]
    checked = client.post("/payments/RE%2F2026%2F7/verify", headers=key)
    assert checked.status_code == 200 and checked.json()["checked"] is True
    assert client.get("/payments/export", headers=key).headers["content-type"].startswith("text/csv")
    assert client.get("/payments/%20", headers=key).status_code == 404
    assert client.get("/payments/?confirmation=FAILED", headers=key).json()["payments"] == []


def test_a_number_two_suppliers_use_is_never_answered_with_the_first_one(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _renumber(runtime, legitimate="2026-7", suspicious="2026-7")
    client = _client(runtime)

    for response in (
        client.get("/payments/2026-7", headers={"X-API-Key": "log-key"}),
        client.post("/payments/2026-7/verify", headers={"X-API-Key": "log-key"}),
    ):
        assert response.status_code == 409
        detail = response.json()["detail"]
        assert detail["code"] == "payment_reference_ambiguous"
        found = {match["invoice_id"]: match for match in detail["matches"]}
        assert set(found) == {runtime["legitimate_id"], runtime["suspicious_id"]}
        assert found[runtime["legitimate_id"]]["outcome"]["success"] is True
        assert found[runtime["suspicious_id"]]["outcome"]["success"] is not True
    # The ids it names open one payment each.
    assert payment_report(runtime["workflow"], runtime["legitimate_id"])["reference"]["matched_by"] == "invoice_id"


def test_the_amount_of_a_payment_is_what_was_paid(runtime):
    """The invoice can be linked to a bill with another amount after its payment."""
    _settle(runtime, runtime["legitimate_id"])
    paid = list_payments(runtime["workflow"])
    with closing(sqlite3.connect(runtime["settings"].database_path)) as connection, connection:
        connection.execute("UPDATE invoices SET data_json=json_set(data_json,'$.amount_units',7000000)")
    assert list_payments(runtime["workflow"])["totals"]["value_usdc"] == paid["totals"]["value_usdc"] == "250"
    report = payment_report(runtime["workflow"], runtime["legitimate_id"])
    assert (report["settlement"]["amount_usdc"], report["invoice"]["amount"]) == ("250", "7")


@pytest.mark.parametrize(("currency", "amount"), [("USDC", "250"), ("EUR", None)])
def test_the_report_of_an_unpaid_invoice_does_not_call_euros_usdc(runtime, currency, amount):
    with closing(sqlite3.connect(runtime["settings"].database_path)) as connection, connection:
        connection.execute("UPDATE invoices SET data_json=json_set(data_json,'$.currency',?)", (currency,))
    report = payment_report(runtime["workflow"], runtime["legitimate_id"])
    assert (report["settlement"]["amount_usdc"], report["invoice"]["currency"]) == (amount, currency)


def test_the_currency_of_a_payment_is_the_one_that_was_paid(runtime):
    _settle(runtime, runtime["legitimate_id"])
    with closing(sqlite3.connect(runtime["settings"].database_path)) as connection, connection:
        connection.execute("UPDATE invoices SET data_json=json_set(data_json,'$.currency','EUR')")
    row = list_payments(runtime["workflow"])["payments"][0]
    assert (row["amount_units"], row["currency"]) == (250_000_000, "USDC")
    report = payment_report(runtime["workflow"], runtime["legitimate_id"])
    assert (report["settlement"]["currency"], report["invoice"]["currency"]) == ("USDC", "EUR")


def test_the_transaction_hash_is_not_the_payment_id(runtime):
    """The double used to derive one from the other, which made a lookup bug invisible."""
    _settle(runtime, runtime["legitimate_id"])
    stored = runtime["store"].get_payment(runtime["legitimate_id"])

    assert stored["transaction_hash"] != stored["payment_id"]


def test_an_unknown_reference_is_a_404_with_a_code(runtime):
    client = _client(runtime)
    response = client.get("/payments/does-not-exist", headers={"X-API-Key": "log-key"})

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "payment_not_found"
    with pytest.raises(LookupError):
        payment_report(runtime["workflow"], "does-not-exist")


# --------------------------------------------------------------------------------------
# What the report must never hand back
# --------------------------------------------------------------------------------------


def test_the_report_never_returns_reusable_authorization_material(runtime):
    _settle(runtime, runtime["legitimate_id"])
    signature = runtime["store"].get_payment(runtime["legitimate_id"])["signature"]

    report = payment_report(runtime["workflow"], runtime["legitimate_id"])

    assert signature not in str(report)
    assert "signature" not in report["settlement"]
    # The reader still gets the useful fact: the permit verifies against the configured signer.
    assert report["authorization"]["signature_verified"] is True
    assert report["authorization"]["signer_address"]


def test_the_report_carries_the_integrity_verdict_of_the_chain(runtime):
    _settle(runtime, runtime["legitimate_id"])
    with closing(sqlite3.connect(runtime["settings"].database_path)) as connection, connection:
        connection.execute("UPDATE audit_events SET payload_json='{}' WHERE id=1")

    report = payment_report(runtime["workflow"], runtime["legitimate_id"])

    assert report["audit"]["ok"] is False
    assert report["audit"]["reason"]


# --------------------------------------------------------------------------------------
# The log
# --------------------------------------------------------------------------------------


def test_the_log_counts_each_outcome_and_totals_the_value(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _settle(runtime, _extra_eligible_invoice(runtime))
    uncertain = next(
        invoice.id
        for invoice, _state in runtime["store"].list_invoices()
        if runtime["store"].get_payment(invoice.id) and invoice.id != runtime["legitimate_id"]
    )
    _set_payment(runtime, uncertain, {"confirmation_status": "UNCERTAIN"}, WorkflowState.NEEDS_RECONCILIATION.value)

    log = list_payments(runtime["workflow"])

    assert log["count"] == 2
    assert log["totals"]["settled"] == 1
    assert log["totals"]["unconfirmed"] == 1
    assert Decimal(log["totals"]["value_usdc"]) > 0
    # Newest first, and every row carries its own verdict rather than leaving it to the reader.
    assert all(row["outcome"]["code"] for row in log["payments"])


@pytest.mark.parametrize("status", ["FAILED", "UNCERTAIN", "SUBMITTING"])
def test_the_paid_total_leaves_out_money_that_did_not_go_out_for_sure(runtime, status):
    _settle(runtime, runtime["legitimate_id"])
    paid = list_payments(runtime["workflow"])["totals"]["value_usdc"]
    other = _extra_eligible_invoice(runtime)
    _settle(runtime, other)
    assert Decimal(list_payments(runtime["workflow"])["totals"]["value_usdc"]) > Decimal(paid)

    _set_payment(runtime, other, {"confirmation_status": status}, WorkflowState.NEEDS_RECONCILIATION.value)
    assert list_payments(runtime["workflow"])["totals"]["value_usdc"] == paid

    booked_later = {"confirmation_status": "CONFIRMED", "erp_status": "PENDING"}
    _set_payment(runtime, other, booked_later, WorkflowState.ERP_PENDING.value)
    assert Decimal(list_payments(runtime["workflow"])["totals"]["value_usdc"]) > Decimal(paid)


def test_an_open_payment_is_never_the_one_that_is_cut_off(runtime):
    _settle(runtime, runtime["legitimate_id"])
    others = [_extra_eligible_invoice(runtime, f"PINV-MANY-{number}") for number in range(3)]
    for invoice_id in others:
        _settle(runtime, invoice_id)
    unclear, failed = others[0], others[1]
    no_date = {"settled_at": None, "erp_status": "PENDING"}
    _set_payment(
        runtime, unclear, {**no_date, "confirmation_status": "UNCERTAIN"}, WorkflowState.NEEDS_RECONCILIATION.value
    )
    _set_payment(runtime, failed, {**no_date, "confirmation_status": "FAILED"}, WorkflowState.FAILED.value)

    log = list_payments(runtime["workflow"], limit=2, open_first=True)
    assert [row["invoice_id"] for row in log["payments"]] == [unclear, failed]
    assert (log["count"], log["shown"], log["totals"]["unconfirmed"]) == (4, 2, 1)
    # The console reads this route.
    served = _client(runtime).get("/payments", headers={"X-API-Key": "log-key"}).json()
    assert [row["invoice_id"] for row in served["payments"]][:2] == [unclear, failed]
    dates = [row["settled_at"] for row in served["payments"][2:]]
    assert dates == sorted(dates, reverse=True)


def test_the_log_counts_a_payment_that_is_on_its_way(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _set_payment(runtime, runtime["legitimate_id"], {"confirmation_status": "SUBMITTING"}, "SUBMITTED")
    assert list_payments(runtime["workflow"])["totals"]["in_flight"] == 1


def test_the_log_totals_a_fractional_amount_exactly(runtime):
    """A nano payment is the case that broke the first version: a total summed from rendered strings."""
    from datetime import date, timedelta

    from arc_payables import seed
    from arc_payables.domain import InvoiceLine

    payable = seed._erp_payable(
        external_id="PINV-NANO-1",
        invoice_number="NANO-1",
        amount_units=10_000,
        invoice_currency="USD",
        invoice_date=date.today() - timedelta(days=1),
        due_date=date.today(),
        lines=(InvoiceLine("INDUSTRIAL-FILTER", "1", 10_000, "POL-ACME-2026-001-1", ("PRL-ACME-2026-001-1",)),),
        purchase_order_ids=("PO-ACME-2026-001",),
        receipt_ids=("PR-ACME-2026-001",),
    )
    runtime["store"].seed_fixture("erp_payable", payable["invoice_id"], payable)
    invoice = seed._local_invoice(payable, Decimal("1"), payee_address=seed.APPROVED_WALLET)
    created, _ = runtime["workflow"].create_invoice(invoice, "nano-1")
    _settle(runtime, created.id, fee_units=2_964)

    log = list_payments(runtime["workflow"])

    assert Decimal(log["totals"]["value_usdc"]) == Decimal("0.01")
    assert Decimal(log["totals"]["fees_usdc"]) == Decimal("0.002964")
    assert log["payments"][0]["amount_usdc"] == "0.01"


def test_the_log_filters_by_confirmation_and_ledger_status(runtime):
    _settle(runtime, runtime["legitimate_id"])
    _settle(runtime, _extra_eligible_invoice(runtime))
    uncertain = next(
        invoice.id
        for invoice, _state in runtime["store"].list_invoices()
        if runtime["store"].get_payment(invoice.id) and invoice.id != runtime["legitimate_id"]
    )
    _set_payment(
        runtime,
        uncertain,
        {"confirmation_status": "UNCERTAIN", "erp_status": "PENDING"},
        WorkflowState.NEEDS_RECONCILIATION.value,
    )

    assert list_payments(runtime["workflow"], confirmation="CONFIRMED")["count"] == 1
    assert list_payments(runtime["workflow"], confirmation="UNCERTAIN")["count"] == 1
    assert list_payments(runtime["workflow"], ledger="RECORDED")["count"] == 1


def test_a_payment_that_never_happened_is_absent_from_the_log(runtime):
    log = list_payments(runtime["workflow"])

    assert log["count"] == 0
    assert log["payments"] == []
    assert log["totals"]["value_usdc"] == "0"


# --------------------------------------------------------------------------------------
# The live re-check
# --------------------------------------------------------------------------------------


def test_the_recheck_asks_the_provider_again_without_changing_anything(runtime):
    _settle(runtime, runtime["legitimate_id"])
    before = runtime["store"].get_payment(runtime["legitimate_id"])

    outcome = verify_payment(runtime["workflow"], runtime["legitimate_id"])

    assert outcome["checked"] is True
    assert outcome["provider_status"] == "CONFIRMED"
    assert outcome["agrees_with_record"] is True
    assert runtime["store"].get_payment(runtime["legitimate_id"]) == before


def test_the_recheck_reports_a_disagreeing_fee_rather_than_hiding_it(runtime):
    _settle(runtime, runtime["legitimate_id"], fee_units=10_000)
    # A record that disagrees with the chain: the booked fee is what a human typed, or an old bug.
    # The total and the stage move together: a settlement-fee disagreement is a consistent record
    # whose settlement stage differs from what the provider reports.
    _set_payment(
        runtime,
        runtime["legitimate_id"],
        {"fee_units": 999, "fee_breakdown": {"guard": 999}},
        WorkflowState.ERP_RECORDED.value,
    )

    outcome = verify_payment(runtime["workflow"], runtime["legitimate_id"])

    assert outcome["fee_units_recorded"] == 999
    assert outcome["fee_units_reported_now"] == 10_000
    assert outcome["fee_agrees"] is False


def test_a_provider_that_cannot_answer_is_reported_not_raised(runtime, monkeypatch):
    _settle(runtime, runtime["legitimate_id"])

    def broken(payment):
        raise RuntimeError("the rpc is down")

    monkeypatch.setattr(runtime["payment"], "inspect_payment", broken)

    outcome = verify_payment(runtime["workflow"], runtime["legitimate_id"])

    assert outcome["checked"] is False
    assert "the rpc is down" in outcome["detail"]


def test_the_audit_endpoints_need_the_key_and_are_documented(runtime):
    _settle(runtime, runtime["legitimate_id"])
    client = _client(runtime)

    assert client.get("/payments").status_code == 401
    assert client.get("/payments/x").status_code == 401
    assert client.post("/payments/x/verify").status_code == 401
    assert client.get("/payments", headers={"X-API-Key": "log-key"}).status_code == 200
    report = client.get(f"/payments/{runtime['legitimate_id']}", headers={"X-API-Key": "log-key"}).json()
    assert report["outcome"]["code"] == SETTLED
    spec = client.get("/openapi.json").json()
    assert "/payments" in spec["paths"] and "/payments/{reference}/verify" in spec["paths"]


def _copy_payment(runtime, number: int, **invoice_fields) -> None:
    store = runtime["store"]
    payment = store.get_payment(runtime["legitimate_id"])
    fields = {"id": f"copy-{number}", "invoice_number": f"COPY-{number}", "purchase_invoice_id": f"PINV-COPY-{number}"}
    copy = replace(store.get_invoice(runtime["legitimate_id"]), **{**fields, **invoice_fields})
    store.create_invoice(copy, f"copy-key-{number}")
    own = {"payment_id": f"0x{number:064x}", "invoice_id": copy.id, "idempotency_key": f"copy-pay-{number}"}
    store.create_payment(copy.id, {**payment, **own})


def _export(runtime) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(runtime["client"].get("/payments/export").text)))


def test_the_export_has_every_payment_and_the_page_says_how_many_it_shows(runtime):
    _settle(runtime, runtime["legitimate_id"])
    for number in range(MAX_ROWS + 5):
        _copy_payment(runtime, number)

    listed = runtime["client"].get("/payments").json()

    assert (listed["count"], listed["shown"], len(listed["payments"])) == (MAX_ROWS + 6, MAX_ROWS, MAX_ROWS)
    assert len({row["invoice_number"] for row in _export(runtime)}) == MAX_ROWS + 6


def test_the_export_holds_no_formula_and_leaves_numbers_alone(runtime):
    _settle(runtime, runtime["legitimate_id"])
    formulas = ['=HYPERLINK("http://x.test","A")', "+1+2", "-2+3", "@SUM(A1)", "\t=1+1", "\r=1+1", "=5"]
    plain = ["-123", "+49", "-1,50", "2026-12-25", "12/2026", "INV-1=2", "'quoted"]
    for number, invoice_number in enumerate([*formulas, *plain]):
        _copy_payment(runtime, number, invoice_number=invoice_number)
    _copy_payment(runtime, 99, purchase_invoice_id="=1+1")

    text = runtime["client"].get("/payments/export").text
    rows = list(csv.DictReader(io.StringIO(text, newline="")))

    numbers = {row["invoice_number"] for row in rows}
    assert {f"'{formula}" for formula in formulas} <= numbers
    assert set(plain) <= numbers
    assert not numbers & set(formulas)
    assert next(row for row in rows if row["invoice_number"] == "COPY-99")["purchase_invoice_id"] == "'=1+1"
    assert {row["amount_usdc"] for row in rows} == {"250"}
