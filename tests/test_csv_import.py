"""Uploading a list of invoices: what is refused, what is written, and what happens to it afterwards."""

from __future__ import annotations

import re
import shutil
import sqlite3
import subprocess
import unicodedata
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from arc_payables import csv_import, worker
from arc_payables.api import create_app
from arc_payables.auth import MUTATIONS
from arc_payables.seed import APPROVED_WALLET, SUPPLIER_ID
from arc_payables.service import ReviewerRevoked
from arc_payables.settings import Settings

NODE = shutil.which("node")
TODAY = date.today().isoformat()
WALLET = "0x" + "2" * 40
OTHER_WALLET = "0x" + "3" * 40
HEADER = "invoice_number,supplier,amount,due_date,supplier_wallet,wallet_verified\n"
GOOD = HEADER + f"INV-1,Northwind,250.00,{TODAY},{WALLET},yes\nINV-2,Contoso Ltd,85.5,{TODAY},,\n"
TEMPLATE = Path(csv_import.__file__).parent / "web" / "payables-template.csv"


@pytest.fixture
def empty(tmp_path):
    """A new deployment with nothing in it."""
    settings = Settings(_env_file=None, database_path=tmp_path / "csv.sqlite3", approval_token="token")
    app = create_app(settings=settings)
    workflow = app.state.workflow
    return {"client": TestClient(app), "workflow": workflow, "store": workflow.store, "settings": settings}


def _check(runtime, content: str) -> dict:
    response = runtime["client"].post("/invoices/csv", json={"content": content})
    assert response.status_code == 200, response.text
    return response.json()


def _import(runtime, content: str) -> dict:
    body = {"content": content, "plan_id": _check(runtime, content)["plan_id"]}
    response = runtime["client"].post("/invoices/csv", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _problems(runtime, content: str) -> list[tuple[int, str]]:
    checked = _check(runtime, content)
    assert checked["ready"] is (not checked["problems"])
    return [(problem["line"], problem["column"]) for problem in checked["problems"]]


def _written(runtime) -> tuple:
    store = runtime["store"]
    kinds = ("supplier", "erp_payable", "screening")
    return len(store.list_invoices()), *(store.list_fixtures(kind) for kind in kinds)


def test_checking_a_file_writes_nothing(empty):
    checked = _check(empty, GOOD)

    assert (checked["ready"], checked["new"], checked["without_verified_wallet"]) == (True, 2, 1)
    assert checked["rows"][0] == {
        "line": 2,
        "invoice_number": "INV-1",
        "supplier": "Northwind",
        "amount": "250",
        "invoice_date": TODAY,
        "due_date": TODAY,
        "supplier_wallet": WALLET,
        "wallet_verified": True,
        "already_imported": False,
    }
    assert _written(empty) == (0, [], [], [])


def test_an_imported_invoice_goes_through_checks_review_and_a_simulated_payment(empty):
    imported = _import(empty, GOOD)
    assert (imported["imported"], imported["states"]) == (2, {"ESCALATED": 1, "HELD": 1})
    client, (payable, unverified) = empty["client"], imported["invoice_ids"]

    failing = {
        c["code"] for c in client.get(f"/invoices/{payable}").json()["decision"]["policy_checks"] if not c["passed"]
    }
    assert failing == {"missing_purchase_order", "missing_receipt"}
    review = {"reviewer": "Ana", "approved": True, "note": "Known supplier", "acknowledged_checks": sorted(failing)}
    approved = client.post(f"/invoices/{payable}/approval", json=review, headers={"X-Approval-Token": "token"})
    assert approved.json()["state"] == "ELIGIBLE"
    paid = client.post(f"/invoices/{payable}/payment").json()
    assert (paid["state"], paid["payment"]["recipient"]) == ("ERP_RECORDED", WALLET)

    assert client.post(f"/invoices/{unverified}/payment").status_code == 409


def test_the_same_file_twice_adds_nothing(empty):
    first = _import(empty, GOOD)
    before = _written(empty)

    again = _check(empty, GOOD)
    assert (again["ready"], again["new"], again["already_imported"]) == (True, 0, 2)
    assert again["changed_suppliers"] == []
    second = _import(empty, GOOD)

    assert (second["imported"], second["invoice_ids"]) == (0, first["invoice_ids"])
    assert _written(empty) == before


def test_a_later_day_does_not_change_the_date_of_an_imported_invoice(empty):
    store, accounting = empty["store"], empty["workflow"].accounting
    _import(empty, GOOD)
    later = date.today() + timedelta(days=3)
    plan = csv_import.plan_import(store, accounting, GOOD, today=later)
    assert plan.problems == [] and {row.invoice_date.isoformat() for row in plan.rows} == {TODAY}


def test_a_second_file_can_add_the_wallet_and_its_invoice_is_checked_again(empty):
    _import(empty, GOOD)
    more = HEADER + f"INV-2,contoso  ltd,85.50,{TODAY},{OTHER_WALLET},yes\n"

    assert _check(empty, more)["changed_suppliers"] == ["Contoso Ltd"]
    result = _import(empty, more)

    assert (result["imported"], result["states"]) == (0, {"ESCALATED": 1})


@pytest.mark.parametrize("cell,verified", [("", True), ("yes", True), ("no", False)])
def test_an_empty_cell_neither_verifies_a_wallet_nor_takes_it_back(empty, cell, verified):
    _import(empty, GOOD)
    checked = _check(empty, HEADER + f"INV-9,Northwind,1.00,{TODAY},{WALLET},{cell}\n")
    assert checked["rows"][0]["wallet_verified"] is verified
    moved = _check(empty, HEADER + f"INV-9,Northwind,1.00,{TODAY},{OTHER_WALLET},\n")
    assert moved["rows"][0]["wallet_verified"] is False, "the old wallet's verification does not cover a new one"


def test_a_changed_wallet_of_a_supplier_paid_before_still_needs_a_reviewer(runtime):
    workflow, client = runtime["workflow"], runtime["client"]
    workflow.evaluate(runtime["legitimate_id"])
    workflow.submit_payment(runtime["legitimate_id"])

    result = _import(runtime, HEADER + f"NEW-1,{SUPPLIER_ID},10.00,{TODAY},{OTHER_WALLET},yes\n")

    checks = client.get(f"/invoices/{result['invoice_ids'][0]}").json()["decision"]["policy_checks"]
    assert "supplier_wallet_changed" in {check["code"] for check in checks if not check["passed"]}


def test_a_supplier_on_record_is_found_by_name_and_keeps_its_wallet(runtime):
    checked = _check(runtime, HEADER + f"NEW-1,acme industrial supply (demo),10.00,{TODAY},,\n")
    assert checked["rows"][0]["supplier_wallet"] == APPROVED_WALLET
    assert checked["rows"][0]["wallet_verified"] is True
    assert checked["changed_suppliers"] == []


def test_a_flagged_wallet_stays_flagged(empty):
    empty["store"].seed_fixture("screening", WALLET, {"status": "FLAGGED"})
    result = _import(empty, GOOD)
    decision = empty["store"].get_decision(result["invoice_ids"][0])
    assert "screening_flagged" in {check["code"] for check in decision["policy_checks"] if not check["passed"]}


@pytest.mark.parametrize(
    "row,problem",
    [
        (f",Northwind,1.00,{TODAY},,", "invoice_number"),
        (f"A,,1.00,{TODAY},,", "supplier"),
        (f"{'A' * 141},Northwind,1.00,{TODAY},,", "invoice_number"),
        (f'"A\nB",Northwind,1.00,{TODAY},,', "invoice_number"),
        (f"A,Northwind,0.00,{TODAY},,", "amount"),
        (f"A,Northwind,-5,{TODAY},,", "amount"),
        (f"A,Northwind,1e3,{TODAY},,", "amount"),
        (f"A,Northwind,1.005,{TODAY},,", "amount"),
        (f"A,Northwind,$12,{TODAY},,", "amount"),
        (f'A,Northwind,"1,250.00",{TODAY},,', "amount"),
        (f'A,Northwind,"1250,00",{TODAY},,', "amount"),
        ("A,Northwind,1.00,31/01/2027,,", "due_date"),
        ("A,Northwind,1.00,2027-02-30,,", "due_date"),
        ("A,Northwind,1.00,20270131,,", "due_date"),
        ("A,Northwind,1.00,2027-W04-7,,", "due_date"),
        ("A,Northwind,1.00,,,", "due_date"),
        (f"A,Northwind,1.00,{TODAY},0x123,", "supplier_wallet"),
        (f"A,Northwind,1.00,{TODAY},0x{'0' * 40},", "supplier_wallet"),
        (f"A,Northwind,1.00,{TODAY},0x2222_{'2' * 35},yes", "supplier_wallet"),
        (f"A,Northwind,1.00,{TODAY},0x5aaeb6053F3E94C9b9A09f33669435E7Ef1BeAed,yes", "supplier_wallet"),
        (f"A,Northwind,1.00,{TODAY},{WALLET},maybe", "wallet_verified"),
        (f"A,Northwind,1.00,{TODAY},,yes", "wallet_verified"),
        (f"A,North,wind,1.00,{TODAY},,", ""),
    ],
)
def test_a_cell_that_cannot_be_used_is_named_with_its_line(empty, row, problem):
    good = f"OK-1,Contoso,5.00,{TODAY},,\n"
    content = HEADER + good + "\n" + row + "\n"

    assert _problems(empty, content) == [(4, problem)]

    refused = empty["client"].post("/invoices/csv", json={"content": content, "plan_id": "x"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "csv_has_problems")
    assert _written(empty) == (0, [], [], []), "the good row is not imported either"


@pytest.mark.parametrize(
    "second,problem",
    [
        (f"INV-1,NORTHWIND,250.00,{TODAY},,", "invoice_number"),
        (f"inv 001,Northwind,99.00,{TODAY},,", "invoice_number"),
        (f"INV-3,Northwind,1.00,{TODAY},{OTHER_WALLET},", "supplier_wallet"),
        (f"INV-3,Northwind,1.00,{TODAY},,no", "wallet_verified"),
    ],
)
def test_rows_that_contradict_each_other_are_refused(empty, second, problem):
    content = HEADER + f"INV-1,Northwind,250.00,{TODAY},{WALLET},yes\n{second}\n"
    assert _problems(empty, content) == [(3, problem)]


@pytest.mark.parametrize("amount,due", [("251.00", TODAY), ("250.00", "2030-01-01")])
def test_an_imported_invoice_cannot_be_changed_by_a_later_file(empty, amount, due):
    _import(empty, GOOD)
    assert _problems(empty, HEADER + f"INV-1,Northwind,{amount},{due},,\n") == [(2, "invoice_number")]


def test_an_invoice_from_somewhere_else_is_not_taken_over(runtime):
    number = runtime["store"].get_invoice(runtime["legitimate_id"]).invoice_number
    assert _problems(runtime, HEADER + f"{number},{SUPPLIER_ID},1.00,{TODAY},,\n") == [(2, "invoice_number")]


def test_two_suppliers_with_one_name_have_to_be_named_by_id(runtime):
    store = runtime["store"]
    supplier = store.get_supplier_fixture(SUPPLIER_ID)
    store.seed_fixture("supplier", "SUP-TWIN", {**supplier, "id": "SUP-TWIN"})
    assert _problems(runtime, HEADER + f"A,{supplier['name']},1.00,{TODAY},,\n") == [(2, "supplier")]
    assert _problems(runtime, HEADER + f"A,SUP-TWIN,1.00,{TODAY},,\n") == []


@pytest.mark.parametrize(
    "content,said",
    [
        ("\n\n", "empty"),
        (HEADER, "no invoices"),
        ("supplier,amount\nA,1\n", "Missing: invoice_number, due_date"),
        ("supplier," + HEADER + "x\n", "twice: supplier"),
        (HEADER + 'A,"Northwind,1.00', "not valid CSV"),
        (HEADER + "A,Caf\ufffd,1.00,2027-01-01,,\n", "UTF-8"),
        (HEADER + f"A,Northwind,1.00,{TODAY},,\n" * 201, "more than 200 rows"),
    ],
)
def test_a_file_that_cannot_be_read_says_why(empty, content, said):
    response = empty["client"].post("/invoices/csv", json={"content": content})
    assert (response.status_code, response.json()["error"]["code"]) == (422, "csv_unreadable")
    assert said in response.json()["error"]["message"]


def test_a_file_at_its_limits_is_read(empty):
    longest = f"{'A' * 140},Northwind,1.00,{TODAY},,\n"
    rows = "".join(f"INV-{number},Northwind,1.00,{TODAY},,\n" for number in range(199))
    checked = _check(empty, HEADER + longest + rows)
    assert (checked["ready"], checked["new"]) == (True, 200)


def test_a_problem_has_the_line_it_has_in_the_file(empty):
    assert _problems(empty, f"\n\n{HEADER}\nA,Northwind,x,{TODAY},,\n") == [(5, "amount")]


@pytest.mark.parametrize("separator", [";", "\t"])
def test_a_spreadsheet_export_is_read_whatever_its_separator_and_spelling(empty, separator):
    header = ["\ufeffInvoice Number", "Supplier", "Amount", "Due-Date", "Notes"]
    content = "\r\n".join(separator.join(row) for row in (header, ["7", "Müller, Söhne & Co", "9.90", TODAY, "x"]))
    checked = _check(empty, content)
    assert checked["ignored_columns"] == ["notes"]
    assert (checked["rows"][0]["supplier"], checked["rows"][0]["amount"]) == ("Müller, Söhne & Co", "9.9")


def test_the_template_is_a_file_the_import_accepts(empty):
    served = empty["client"].get("/console/payables-template.csv")
    assert served.status_code == 200 and served.text == TEMPLATE.read_text()
    checked = _check(empty, served.text)
    assert (checked["ready"], checked["new"], checked["without_verified_wallet"]) == (True, 2, 1)
    assert checked["ignored_columns"] == []


def test_an_import_that_stopped_halfway_is_finished_by_the_worker_or_the_same_file(empty, monkeypatch):
    workflow = empty["workflow"]
    imported = workflow.import_invoice

    def stopped(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(workflow, "import_invoice", stopped)
    plan = csv_import.plan_import(empty["store"], workflow.accounting, GOOD)
    with pytest.raises(KeyboardInterrupt):
        csv_import.run_import(workflow, workflow.accounting, plan)
    monkeypatch.setattr(workflow, "import_invoice", imported)
    assert empty["store"].list_invoices() == []

    assert _check(empty, GOOD)["new"] == 2
    worker.run_pass(workflow, rescreen=False, intake=True)

    assert len(empty["store"].list_invoices()) == 2
    assert (_import(empty, GOOD)["imported"], len(empty["store"].list_invoices())) == (0, 2)


def test_a_rejected_or_paid_invoice_is_left_as_it_is(empty):
    client, workflow = empty["client"], empty["workflow"]
    first, _second = _import(empty, GOOD)["invoice_ids"]
    workflow.approve(first, {"reviewer": "Ana", "approved": False, "note": "No", "acknowledged_checks": []})
    result = _import(empty, HEADER + f"INV-1,Northwind,250.00,{TODAY},{OTHER_WALLET},yes\n")
    assert result["states"] == {"HELD": 1}
    assert client.get(f"/invoices/{first}").json()["rejected"] is True


def test_anything_that_is_not_simulated_and_the_hosted_demo_refuse_a_file(empty, tmp_path):
    def refused(settings: Settings, **providers) -> None:
        client = TestClient(create_app(settings=settings, **providers))
        response = client.post("/invoices/csv", json={"content": GOOD}, headers={"X-API-Key": "key"})
        assert (response.status_code, response.json()["error"]["code"]) == (409, "csv_import_unavailable")
        setup = client.get("/setup", headers={"X-API-Key": "key"}).json()
        assert setup["deployment"]["csv_import_available"] is False

    base = {"_env_file": None, "auth_mode": "testnet_tokens", "api_key": "key", "approval_token": "token"}
    refused(Settings(**base, database_path=tmp_path / "a.sqlite3", accounting_provider="frappe"))
    refused(Settings(**base, database_path=tmp_path / "b.sqlite3", payment_provider="circle"))
    refused(Settings(_env_file=None, database_path=tmp_path / "c.sqlite3", hosted_demo=True))
    refused(Settings(**base, database_path=tmp_path / "d.sqlite3", screening_provider="opensanctions"))
    refused(Settings(**base, database_path=tmp_path / "e.sqlite3", decision_layer="dual_process"))
    assert empty["client"].get("/setup").json()["deployment"]["csv_import_available"] is True


def test_importing_needs_the_operator_role():
    assert MUTATIONS["import_csv"] == "operate"


def test_an_amount_that_does_not_convert_exactly_is_refused(empty):
    accounting = empty["workflow"].accounting
    accounting.rate = accounting.rate * 3
    assert _problems(empty, HEADER + f"A,Northwind,1.00,{TODAY},,\n") == [(2, "amount")]


def test_the_plan_is_not_run_with_a_problem_in_it(empty):
    workflow = empty["workflow"]
    plan = csv_import.plan_import(empty["store"], workflow.accounting, GOOD)
    broken = replace(plan, problems=[csv_import.Problem(2, "amount", "x")])
    with pytest.raises(csv_import.WorkflowError):
        csv_import.run_import(workflow, workflow.accounting, broken)
    assert _written(empty) == (0, [], [], [])


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_preview_says_what_will_not_be_paid_and_what_changes(tmp_path):
    source = (TEMPLATE.parent / "csvimport.js").read_text()
    count = re.search(r"const count = .*\n", source).group()
    notes = re.search(r"export (function previewNotes.*?\n\}\n)", source, re.S).group(1)
    script = tmp_path / "notes.mjs"
    script.write_text(
        "import assert from 'node:assert/strict';\n"
        + count
        + notes
        + """
const base = { new: 0, without_verified_wallet: 0, changed_suppliers: [], to_recheck: 0, already_imported: 0, ignored_columns: [] };
assert.deepEqual(previewNotes(base), []);
const said = previewNotes({ new: 2, without_verified_wallet: 1, changed_suppliers: ['Contoso'], to_recheck: 3, already_imported: 1, ignored_columns: ['notes'] });
assert.ok(said[0].includes('wait for a reviewer'));
assert.ok(said[1].startsWith('1 invoice without a verified wallet') && said[1].includes('cannot be paid'));
assert.ok(said[2].endsWith('Contoso.') && said[3].startsWith('3 invoices already here') && said[4].startsWith('1 invoice is already here') && said[5].endsWith('notes.'));
"""
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_the_records_of_a_file_are_written_together_or_not_at_all(empty):
    with pytest.raises(sqlite3.IntegrityError):
        empty["store"].seed_fixtures([("supplier", "A", {}), ("supplier", None, {}), ("supplier", "C", {})])
    assert empty["store"].list_fixtures("supplier") == []


def test_an_invoice_imported_in_another_currency_is_a_problem_and_changes_nothing(empty):
    _import(empty, GOOD)
    before = _written(empty)
    empty["workflow"].accounting.invoice_currency = "EUR"
    content = HEADER + f"INV-2,Contoso Ltd,85.50,{TODAY},{OTHER_WALLET},yes\n"

    assert _problems(empty, content) == [(2, "amount")]
    assert empty["client"].post("/invoices/csv", json={"content": content, "plan_id": "x"}).status_code == 422
    assert _written(empty) == before


def test_the_same_file_finishes_the_checks_of_an_import_that_stopped_after_its_records(empty, monkeypatch):
    workflow = empty["workflow"]
    _import(empty, GOOD)
    more = HEADER + f"INV-2,Contoso Ltd,85.50,{TODAY},{OTHER_WALLET},yes\n"

    def stopped(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(workflow, "evaluate", stopped)
        plan = csv_import.plan_import(empty["store"], workflow.accounting, more)
        with pytest.raises(KeyboardInterrupt):
            csv_import.run_import(workflow, workflow.accounting, plan)

    again = _check(empty, more)
    assert (again["new"], again["changed_suppliers"], again["to_recheck"]) == (0, [], 1)
    result = _import(empty, more)

    assert (result["rechecked"], result["states"]) == (1, {"ESCALATED": 1})
    assert _check(empty, more)["to_recheck"] == 0


def test_a_new_wallet_is_applied_to_the_suppliers_other_unpaid_invoices(empty):
    row = "{},Northwind,10.00," + TODAY + ",{},{}\n"
    held = _import(empty, HEADER + row.format("A", "", "") + row.format("B", "", "") + row.format("R", "", ""))
    assert held["states"] == {"HELD": 3}
    rejection = {"reviewer": "Ana", "approved": False, "note": "No", "acknowledged_checks": []}
    third = held["invoice_ids"][2]
    empty["store"].record_approval(third, rejection, rejected=empty["store"].get_decision(third))

    content = HEADER + row.format("C", WALLET, "yes")
    assert _check(empty, content)["to_recheck"] == 2
    result = _import(empty, content)

    assert (result["imported"], result["rechecked"], result["states"]) == (1, 2, {"ESCALATED": 3})
    assert empty["store"].get_state(third) == "HELD", "a rejected invoice stays as it is"


def test_an_invoice_the_ledger_holds_and_nobody_imported_yet_is_not_added_twice(runtime):
    store = runtime["store"]
    captured = {invoice.invoice_number for invoice, _state in store.list_invoices()}
    waiting = [p for p in store.list_fixtures("erp_payable") if p["invoice_number"] not in captured]
    assert waiting, "the demo ledger has a payable that was not imported"
    row = f"{waiting[0]['invoice_number']},{waiting[0]['supplier_id']},1.00,{TODAY},,\n"
    assert _problems(runtime, HEADER + row) == [(2, "invoice_number")]


def test_one_supplier_typed_in_two_ways_stays_one_supplier(empty, runtime):
    composed, decomposed = (unicodedata.normalize(form, "Müller") for form in ("NFC", "NFD"))
    assert composed != decomposed
    _import(empty, HEADER + f"A,{composed},1.00,{TODAY},,\n")
    assert _check(empty, HEADER + f"A,{decomposed},1.00,{TODAY},,\n")["already_imported"] == 1

    number = runtime["store"].get_invoice(runtime["legitimate_id"]).invoice_number
    row = f"{number},{SUPPLIER_ID.lower()},1.00,{TODAY},,\n"
    assert _problems(runtime, HEADER + row) == [(2, "invoice_number")]


def test_another_spelling_of_an_imported_number_is_refused_in_a_later_file(empty):
    _import(empty, GOOD)
    assert _problems(empty, HEADER + f"INV-001,Northwind,250.00,{TODAY},,\n") == [(2, "invoice_number")]
    assert _problems(empty, HEADER + f"INV-001,Contoso Ltd West,250.00,{TODAY},,\n") == []


def test_a_wallet_a_file_changed_counts_as_a_recent_change_of_the_supplier(empty):
    empty["settings"].risk_supplier_record_review_days = 7
    (invoice_id, _other) = _import(empty, GOOD)["invoice_ids"]
    checks = empty["store"].get_decision(invoice_id)["policy_checks"]
    assert "supplier_record_changed" in {check["code"] for check in checks if not check["passed"]}


def test_an_approval_after_a_rejection_makes_the_invoice_count_again(empty):
    store, approval = empty["store"], {"reviewer": "Ana", "note": "x", "acknowledged_checks": []}
    invoice_id = _import(empty, GOOD)["invoice_ids"][1]
    content = HEADER + f"INV-2,Contoso Ltd,85.50,{TODAY},{OTHER_WALLET},yes\n"
    store.record_approval(invoice_id, {**approval, "approved": False}, rejected=store.get_decision(invoice_id))
    assert _check(empty, content)["to_recheck"] == 0
    store.record_approval(invoice_id, {**approval, "approved": True})
    assert _check(empty, content)["to_recheck"] == 1


def test_a_non_breaking_space_is_read_as_a_space(empty):
    checked = _check(empty, HEADER + f"A,Contoso\u00a0Ltd,1.00,{TODAY},,\nB,Contoso Ltd,1.00,{TODAY},,\n")
    assert (checked["ready"], {row["supplier"] for row in checked["rows"]}) == (True, {"Contoso Ltd"})


@pytest.mark.parametrize("brought_in_by", ["file", "worker", "console"])
def test_an_invoice_linked_to_another_payable_since_is_not_reported_as_new(empty, brought_in_by):
    store, workflow = empty["store"], empty["workflow"]
    content = HEADER + f"A,Northwind,1.00,{TODAY},,\n"
    if brought_in_by == "file":
        _import(empty, content)
    else:
        # The import stopped after its records were written.
        plan = csv_import.plan_import(store, workflow.accounting, content)
        store.seed_fixtures(csv_import._records(workflow.accounting, plan, None))
        if brought_in_by == "worker":
            worker.run_pass(workflow, rescreen=False, intake=True)
        else:
            workflow.import_invoice(plan.rows[0].external_id, "a-random-key-of-the-console")
    ((invoice, _state),) = store.list_invoices()
    payable = store.get_fixture("erp_payable", invoice.purchase_invoice_id)
    store.seed_fixture("erp_payable", "P2", {**payable, "invoice_id": "P2", "invoice_number": "B9"})
    workflow.link_to_purchase_invoice(invoice.id, "P2", "Ana")

    checked = _check(empty, content)
    assert (checked["ready"], checked["new"], checked["already_imported"]) == (True, 0, 1)
    assert _import(empty, content)["imported"] == 0
    assert len(store.list_invoices()) == 1


def test_a_flag_follows_the_supplier_to_a_new_wallet(empty):
    _import(empty, GOOD)
    empty["store"].seed_fixture("screening", WALLET, {"status": "FLAGGED"})
    (invoice_id,) = _import(empty, HEADER + f"INV-1,Northwind,250.00,{TODAY},{OTHER_WALLET},yes\n")["invoice_ids"]
    checks = empty["store"].get_decision(invoice_id)["policy_checks"]
    assert "screening_flagged" in {check["code"] for check in checks if not check["passed"]}


def test_a_person_whose_access_ended_meanwhile_imports_nothing(empty, monkeypatch):
    def revoked(*_args):
        raise ReviewerRevoked("revoked")

    monkeypatch.setattr(empty["store"], "_auth_assert_not_revoked", revoked)
    plan = csv_import.plan_import(empty["store"], empty["workflow"].accounting, GOOD)
    with pytest.raises(csv_import.WorkflowError) as refused:
        csv_import.run_import(empty["workflow"], empty["workflow"].accounting, plan, {"issuer": "i", "subject": "s"})
    assert refused.value.code == "access_revoked"
    assert _written(empty) == (0, [], [], [])


def test_an_amount_split_by_its_separator_is_never_read_as_a_smaller_one(empty):
    header = "invoice_number,supplier,due_date,amount,notes\n"
    assert _problems(empty, header + f"1,N,{TODAY},1,250.00,\n") == [(2, "")]
    assert _check(empty, header + f'1,N,{TODAY},"1250.00",\n')["rows"][0]["amount"] == "1250"


@pytest.mark.parametrize("rows", [("Northwind", "New Ltd"), ("New Ltd", "Northwind")])
@pytest.mark.parametrize("already_clear", [False, True])
def test_a_flag_is_not_cleared_by_another_supplier_with_the_same_wallet(empty, rows, already_clear):
    store = empty["store"]
    _import(empty, GOOD)
    store.seed_fixture("screening", WALLET, {"status": "FLAGGED"})
    if already_clear:
        store.seed_fixture("screening", OTHER_WALLET, {"status": "CLEAR"})
    _import(empty, HEADER + "".join(f"N-{name[:3]},{name},5.00,{TODAY},{OTHER_WALLET},yes\n" for name in rows))
    assert store.get_fixture("screening", OTHER_WALLET)["status"] == "FLAGGED"


def test_a_name_typed_with_compatibility_characters_is_one_supplier_in_one_file(empty):
    content = HEADER + f"1,Acme\u2122,1.00,{TODAY},,\n1,AcmeTM,1.00,{TODAY},,\n"
    assert _problems(empty, content) == [(3, "invoice_number")]


@pytest.mark.parametrize("split", ["1,250.00", "1,250", "1250,50"])
def test_an_amount_split_at_its_comma_is_refused_when_the_last_cell_was_left_off(empty, split):
    header = "invoice_number,supplier,due_date,amount,notes\n"
    assert _problems(empty, header + f"1,N,{TODAY},{split}\n") == [(2, "amount")]
    assert _problems(empty, header + f"1,N,{TODAY},100.00,250\n") == []


def test_an_invoice_someone_else_records_meanwhile_does_not_stop_the_others(empty, monkeypatch):
    workflow, store = empty["workflow"], empty["store"]
    plan = csv_import.plan_import(store, workflow.accounting, GOOD)
    seed = store.seed_fixtures

    def recorded_meanwhile(records, **kwargs):
        seed(records, **kwargs)
        payable = plan.rows[0]
        invoice, _evidence = workflow.accounting.import_invoice(payable.external_id)
        workflow.create_invoice(replace(invoice, purchase_invoice_id=None), "someone-else")

    monkeypatch.setattr(store, "seed_fixtures", recorded_meanwhile)
    result = csv_import.run_import(workflow, workflow.accounting, plan)

    assert [(row["line"], row["invoice_number"]) for row in result["failed"]] == [(2, "INV-1")]
    assert (result["imported"], result["states"]) == (1, {"HELD": 1})


def test_a_number_used_again_years_later_is_accepted_once_the_old_invoice_is_paid(empty):
    """Until then the duplicate check would hold the old one for good, because of the new one."""
    workflow = empty["workflow"]
    header = "invoice_number,supplier,amount,due_date,invoice_date,supplier_wallet,wallet_verified\n"
    old = f"A-1,N,1.00,2020-02-01,2020-01-01,{WALLET},yes\n"
    new = f"A1,N,1.00,{TODAY},{TODAY},{WALLET},yes\n"
    assert _problems(empty, header + old + new) == [(3, "invoice_number")]
    assert _problems(empty, header + new + old) == [(3, "invoice_number")]
    (invoice_id,) = _import(empty, header + old)["invoice_ids"]
    assert _problems(empty, header + new) == [(2, "invoice_number")]

    failing = [c["code"] for c in empty["store"].get_decision(invoice_id)["policy_checks"] if not c["passed"]]
    workflow.approve(invoice_id, {"reviewer": "Ana", "approved": True, "note": "x", "acknowledged_checks": failing})
    workflow.submit_payment(invoice_id)

    growing = _check(empty, header + old + new)
    assert (growing["ready"], growing["new"], growing["already_imported"]) == (True, 1, 1)
    assert _check(empty, header + new + old)["ready"]
    assert _import(empty, header + new)["states"] == {"ESCALATED": 1}
    assert _check(empty, header + old + new)["already_imported"] == 2
    assert _problems(empty, header + new.replace("A1,", "A 1,")) == [(2, "invoice_number")]


def test_two_old_invoices_are_compared_as_the_duplicate_check_does_it(empty):
    header = "invoice_number,supplier,amount,due_date,invoice_date\n"
    rows = "A-1,N,1.00,2020-02-01,2020-01-01\nA1,N,2.00,2022-02-01,2022-01-01\n"
    assert _problems(empty, header + rows) == []
    result = _import(empty, header + rows)
    for invoice_id in result["invoice_ids"]:
        checks = empty["store"].get_decision(invoice_id)["policy_checks"]
        assert "duplicate_number_same_supplier" not in {check["code"] for check in checks if not check["passed"]}


def test_the_last_day_of_the_duplicate_window_still_counts(empty):
    header = "invoice_number,supplier,amount,due_date,invoice_date\n"
    last = date.today() - timedelta(days=empty["settings"].risk_duplicate_window_days)
    older = "A1,N,2.00,2022-02-01,2022-01-01\n"
    assert _problems(empty, header + f"A-1,N,1.00,{TODAY},{last}\n" + older) == [(3, "invoice_number")]
    assert _problems(empty, header + f"A-1,N,1.00,{TODAY},{last - timedelta(days=1)}\n" + older) == []


def test_only_what_the_check_showed_is_imported(empty):
    mine = HEADER + f"INV-1,Northwind,250.00,{TODAY},{WALLET},yes\n"
    checked = _check(empty, mine)
    assert checked["changed_suppliers"] == []
    _import(empty, HEADER + f"INV-7,Northwind,5.00,{TODAY},{OTHER_WALLET},yes\n")
    before = _written(empty)

    refused = empty["client"].post("/invoices/csv", json={"content": mine, "plan_id": checked["plan_id"]})

    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "csv_check_outdated")
    assert _written(empty) == before
    assert _check(empty, mine)["changed_suppliers"] == ["Northwind"]


def test_a_yes_without_a_wallet_does_not_verify_the_wallet_of_another_row(empty):
    wallet, yes = f"A,Northwind,1.00,{TODAY},{WALLET},\n", f"B,Northwind,1.00,{TODAY},,yes\n"
    assert _problems(empty, HEADER + wallet + yes) == [(3, "wallet_verified")]
    assert _problems(empty, HEADER + yes + wallet.replace(",\n", ",yes\n")) == []

    _import(empty, HEADER + wallet)
    assert _check(empty, HEADER + yes)["rows"][0]["wallet_verified"] is True, "it means the wallet on record"
    assert _problems(empty, HEADER + yes + f"C,Northwind,1.00,{TODAY},{OTHER_WALLET},\n") == [(2, "wallet_verified")]


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_a_part_that_is_left_out_is_not_written_as_null(tmp_path):
    source = (TEMPLATE.parent / "csvimport.js").read_text()
    script = tmp_path / "fill.mjs"
    script.write_text(
        "import assert from 'node:assert/strict';\n"
        + re.search(r"export (function fill.*?\n\}\n)", source, re.S).group(1)
        + "let got; fill({ replaceChildren: (...c) => { got = c; } }, 'a', null, 'b'); assert.deepEqual(got, ['a', 'b']);"
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert re.findall(r"replaceChildren\([^)]", source) == ["replaceChildren(."], "only fill() passes children"


def test_two_spellings_of_a_number_are_refused_with_a_future_invoice_date_too(empty):
    header, day = "invoice_number,supplier,amount,due_date,invoice_date\n", date.today() + timedelta(days=1)
    rows = [f"{number},N,1.00,{day},{day}\n" for number in ("A-1", "A1")]
    assert _problems(empty, header + "".join(rows)) == [(3, "invoice_number")]
    _import(empty, header + rows[0])
    assert _problems(empty, header + rows[1]) == [(2, "invoice_number")]


def test_a_list_with_two_spellings_that_are_both_on_record_is_still_accepted(empty):
    """The second one can get there another way, and refusing the list would not undo that."""
    rows = [f"{number},N,1.00,{TODAY},,\n" for number in ("A-1", "A1")]
    store, accounting = empty["store"], empty["workflow"].accounting
    for row in rows:
        plan = csv_import.plan_import(store, accounting, HEADER + row, duplicate_window_days=-1)
        csv_import.run_import(empty["workflow"], accounting, plan)
    assert _check(empty, HEADER + "".join(rows))["already_imported"] == 2


@pytest.mark.parametrize("status", ["FLAGGED", "INCONCLUSIVE", "UNAVAILABLE", "CLEAR"])
def test_a_screening_result_on_the_supplier_itself_goes_to_its_first_wallet(empty, status):
    record = {"id": "SUP-F", "name": "Screened Ltd", "approved_wallet": None, "screening": status}
    empty["store"].seed_fixture("supplier", "SUP-F", record)
    (invoice_id,) = _import(empty, HEADER + f"A,Screened Ltd,1.00,{TODAY},{WALLET},yes\n")["invoice_ids"]

    assert empty["store"].get_fixture("screening", WALLET)["status"] == status
    checks = empty["store"].get_decision(invoice_id)["policy_checks"]
    failing = {check["code"] for check in checks if not check["passed"]}
    assert any(code.startswith("screening") for code in failing) is (status != "CLEAR"), failing


@pytest.mark.parametrize(
    "own,on_wallet,expected",
    [
        ("FLAGGED", None, "FLAGGED"),
        ("FLAGGED", "CLEAR", "FLAGGED"),
        (None, None, "UNAVAILABLE"),
        ("CLEAR", "CLEAR", "CLEAR"),
    ],
)
@pytest.mark.parametrize("new_wallet", [WALLET, OTHER_WALLET])
def test_the_worst_screening_result_of_a_supplier_counts(empty, own, on_wallet, expected, new_wallet):
    store = empty["store"]
    record = {"id": "SUP-F", "name": "Known Ltd", "approved_wallet": WALLET, "wallet_verified": False}
    store.seed_fixture("supplier", "SUP-F", record | ({"screening": own} if own else {}))
    if on_wallet:
        store.seed_fixture("screening", WALLET, {"status": on_wallet})
    _import(empty, HEADER + f"A,Known Ltd,1.00,{TODAY},{new_wallet},yes\n")
    assert store.get_fixture("screening", new_wallet)["status"] == expected


def test_an_exact_supplier_id_is_never_taken_for_another_one(empty):
    for supplier_id, wallet in (("SUP-A", WALLET), ("sup-a", OTHER_WALLET)):
        record = {"id": supplier_id, "name": f"Name {wallet[-1]}", "approved_wallet": wallet, "wallet_verified": True}
        empty["store"].seed_fixture("supplier", supplier_id, record)
    for supplier_id, wallet in (("SUP-A", WALLET), ("sup-a", OTHER_WALLET)):
        (row,) = _check(empty, HEADER + f"A,{supplier_id},1.00,{TODAY},,\n")["rows"]
        assert row["supplier_wallet"] == wallet
    assert _problems(empty, HEADER + f"A,Sup-A,1.00,{TODAY},,\n") == [(2, "supplier")]


def test_other_suppliers_with_a_wallet_that_is_now_flagged_are_checked_again(empty):
    store = empty["store"]
    (acme,) = _import(empty, HEADER + f"A,Acme,1.00,{TODAY},{WALLET},yes\n")["invoice_ids"]
    _import(empty, HEADER + f"B,Beta,1.00,{TODAY},{OTHER_WALLET},yes\n")
    store.seed_fixture("screening", OTHER_WALLET, {"status": "FLAGGED"})

    content = HEADER + f"B,Beta,1.00,{TODAY},{WALLET},yes\n"
    assert _check(empty, content)["to_recheck"] == 2
    _import(empty, content)

    failing = {check["code"] for check in store.get_decision(acme)["policy_checks"] if not check["passed"]}
    assert "screening_flagged" in failing
    assert _check(empty, content)["to_recheck"] == 0


@pytest.mark.parametrize("own,expected", [("FLAGGED", "FLAGGED"), (None, "UNAVAILABLE")])
def test_a_wallet_in_use_without_a_result_does_not_become_clear(empty, own, expected):
    record = {"id": "SUP-D", "name": "Delta", "approved_wallet": WALLET, "wallet_verified": True, "screening": own}
    empty["store"].seed_fixture("supplier", "SUP-D", record)
    _import(empty, HEADER + f"A,Gamma,1.00,{TODAY},{WALLET},yes\n")
    assert empty["store"].get_fixture("screening", WALLET)["status"] == expected


def test_a_space_before_a_quoted_cell_does_not_make_another_supplier(empty):
    content = HEADER + f'A-1,Northwind,250.00,{TODAY},,\nA-1, "Northwind",250.00,{TODAY},,\n'
    assert _problems(empty, content) == [(3, "invoice_number")]
    assert _check(empty, HEADER + f'A-1, "North, wind", "250.00",{TODAY},,\n')["rows"][0]["supplier"] == "North, wind"


def test_an_address_of_the_deployment_itself_is_no_supplier_wallet(empty):
    own = empty["workflow"].own_addresses()
    assert len(own) == 3
    for address in own:
        content = HEADER + f"A,Northwind,1.00,{TODAY},{address},yes\n"
        assert _problems(empty, content) == [(2, "supplier_wallet")]
