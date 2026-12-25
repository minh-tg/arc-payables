"""What a person approves or pays is what their page showed, even when the checks ran again meanwhile."""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_approval_binding import _payable

from arc_payables import seed
from arc_payables.api import create_app
from arc_payables.settings import Settings
from arc_payables.worker import run_pass

NODE = shutil.which("node")
WEB = Path(__file__).resolve().parents[1] / "src" / "arc_payables" / "web"
WALLET_B, WALLET_C = "0x" + "b" * 40, "0x" + "c" * 40
APPROVER = {"X-Approval-Token": "reviewer-token"}


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "shown.sqlite3",
        max_invoice_usdc=Decimal(200),
        approval_token="reviewer-token",
    )
    app = create_app(settings=settings)
    seed.seed_demo(app.state.store)
    return TestClient(app)


def _flow(client):
    return client.app.state.workflow


def _change_wallet(flow, wallet):
    supplier = flow.store.get_fixture("supplier", seed.SUPPLIER_ID)
    flow.store.seed_fixture("supplier", seed.SUPPLIER_ID, {**supplier, "approved_wallet": wallet})
    clear = flow.store.get_fixture("screening", seed.APPROVED_WALLET.lower())
    flow.store.seed_fixture("screening", wallet.lower(), clear)


def _failed(shown):
    return [check["code"] for check in shown["decision"]["policy_checks"] if not check["passed"]]


def _approval(shown, **more):
    return {
        "reviewer": "Dana",
        "approved": True,
        "note": "I called them",
        "acknowledged_checks": _failed(shown),
        **more,
    }


@pytest.fixture
def waiting(client):
    """An invoice a reviewer looks at with wallet B, while the worker has already seen wallet C."""
    flow = _flow(client)
    paid = _payable(flow, "PINV-PAID", 100)
    flow.evaluate(paid)
    flow.submit_payment(paid)
    invoice_id = _payable(flow, "PINV-OPEN", 100)
    _change_wallet(flow, WALLET_B)
    shown = client.post(f"/invoices/{invoice_id}/evaluate").json()
    assert shown["evidence"]["supplier"]["approved_wallet"] == WALLET_B
    _change_wallet(flow, WALLET_C)
    run_pass(flow)
    now = client.get(f"/invoices/{invoice_id}").json()
    assert now["evidence"]["supplier"]["approved_wallet"] == WALLET_C
    assert _failed(now) == _failed(shown), "the reviewer could not tell from the list of problems"
    return invoice_id, shown, now


@pytest.mark.parametrize("name", ["review_hash", "evidence_hash"])
def test_an_approval_of_an_older_result_is_refused(client, waiting, name):
    invoice_id, shown, now = waiting
    url = f"/invoices/{invoice_id}/approval"
    refused = client.post(url, headers=APPROVER, json=_approval(shown, **{name: shown["decision"][name]}))
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "result_changed"
    assert "Look at the new result first" in refused.json()["error"]["message"]
    after = client.get(f"/invoices/{invoice_id}").json()
    assert (after["approvals"], after["state"]) == ([], "ESCALATED")

    accepted = client.post(url, headers=APPROVER, json=_approval(now, **{name: now["decision"][name]}))
    assert (accepted.status_code, accepted.json()["state"]) == (200, "ELIGIBLE")


def test_an_approval_without_the_field_works_as_before(client, waiting):
    invoice_id, shown, _now = waiting
    accepted = client.post(f"/invoices/{invoice_id}/approval", headers=APPROVER, json=_approval(shown))
    assert (accepted.status_code, accepted.json()["state"]) == (200, "ELIGIBLE")


def test_a_rejection_of_an_older_result_is_refused_too(client, waiting):
    invoice_id, shown, _now = waiting
    body = {"reviewer": "Dana", "approved": False, "note": "no", "review_hash": shown["decision"]["review_hash"]}
    assert client.post(f"/invoices/{invoice_id}/approval", headers=APPROVER, json=body).status_code == 409
    assert client.get(f"/invoices/{invoice_id}").json()["rejected"] is False


@pytest.fixture
def payable(client):
    """A supplier that was never paid, so a new wallet needs no reviewer. The payer still sees wallet B."""
    flow = _flow(client)
    invoice_id = _payable(flow, "PINV-PAY", 100)
    flow.store.update_invoice_record(replace(flow.store.get_invoice(invoice_id), invoice_payee_address=None), "TEST")
    _change_wallet(flow, WALLET_B)
    shown = client.post(f"/invoices/{invoice_id}/evaluate").json()
    _change_wallet(flow, WALLET_C)
    now = client.post(f"/invoices/{invoice_id}/evaluate").json()
    assert (shown["state"], now["state"]) == ("ELIGIBLE", "ELIGIBLE")
    return invoice_id, shown, now


@pytest.mark.parametrize("name", ["review_hash", "evidence_hash"])
def test_a_payment_of_an_older_result_is_refused(client, payable, name):
    """The console sends the evidence hash for results from before there was a review hash."""
    invoice_id, shown, now = payable
    url = f"/invoices/{invoice_id}/payment"
    refused = client.post(url, json={name: shown["decision"][name]})
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "result_changed"
    assert client.get(f"/invoices/{invoice_id}").json()["payment"] is None

    body = {name: now["decision"][name]}
    paid = client.post(url, json=body)
    assert (paid.status_code, paid.json()["payment"]["recipient"]) == (200, WALLET_C)
    # Asking again is still harmless, whatever result it names.
    again = client.post(url, json={name: shown["decision"][name]})
    assert (again.status_code, again.json()["payment"]["payment_id"]) == (200, paid.json()["payment"]["payment_id"])


@pytest.mark.parametrize("request_body", [{}, {"json": {}}, {"json": None}])
def test_a_payment_without_the_field_works_as_before(client, payable, request_body):
    invoice_id, _shown, _now = payable
    paid = client.post(f"/invoices/{invoice_id}/payment", **request_body)
    assert (paid.status_code, paid.json()["state"]) == (200, "ERP_RECORDED")


def test_only_accepting_the_reserve_depends_on_the_balance(client):
    flow = _flow(client)
    big, other = _payable(flow, "PINV-BIG", 3_100), _payable(flow, "PINV-SMALL", 100)
    shown = flow.evaluate(big)
    assert "cash_reserve" in _failed(shown)
    flow.evaluate(other)
    flow.submit_payment(other)
    now = flow.evaluate(big)
    assert now["decision"]["review_hash"] == shown["decision"]["review_hash"]
    assert now["decision"]["evidence_hash"] != shown["decision"]["evidence_hash"]


def _function(name):
    found = re.search(rf"export function {name}\(.*?\n\}}\n", (WEB / "invoice.js").read_text(), re.S)
    assert found, f"{name} not found"
    return found.group().replace("export ", "", 1)


@pytest.mark.skipif(NODE is None, reason="node is required for console behavior checks")
def test_the_page_sends_the_result_it_shows(tmp_path):
    script = tmp_path / "shown.mjs"
    script.write_text(
        "import assert from 'node:assert/strict';\n"
        + _function("shownResult")
        + """
const decision = {review_hash: '0xr', evidence_hash: '0xe'};
assert.deepEqual(shownResult(decision, ['amount_limit']), {review_hash: '0xr'});
assert.deepEqual(shownResult(decision), {review_hash: '0xr'});
assert.deepEqual(shownResult(decision, ['amount_limit', 'cash_reserve']), {evidence_hash: '0xe'});
assert.deepEqual(shownResult({evidence_hash: '0xe'}), {evidence_hash: '0xe'}, 'a result from an older version');
"""
    )
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_the_payment_dialog_shows_and_sends_the_checked_result():
    source = (WEB / "invoice.js").read_text()
    assert "{ ...supplier, wallet: snapshot?.approved_wallet || supplier.wallet }" in source
    assert (
        "if (await confirmPayment(invoice, checked, deployment)) "
        "await mutate(`${base}/payment`, { body: shownResult(decision) });"
    ) in source


def test_the_approval_form_sends_it():
    form = re.search(r"await mutate\(`\$\{base\}/approval`.*", (WEB / "invoice.js").read_text())
    assert form and "...shownResult(decision, acknowledged)" in form.group()
