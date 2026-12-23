"""An approval covers exactly the checks the reviewer was asked about."""

from __future__ import annotations

from decimal import Decimal

import pytest
from test_erp_link import _captured_invoice, _link
from test_workflow import _new_invoice

from arc_payables.seed import ATTACKER_WALLET
from arc_payables.service import WorkflowError


@pytest.fixture
def escalated(runtime):
    """An invoice with two checks to review: the payee printed on it, and its amount."""
    runtime["settings"].max_invoice_usdc = Decimal(100)
    invoice = _new_invoice(runtime, invoice_payee_address=ATTACKER_WALLET)
    checks = runtime["workflow"].evaluate(invoice.id)["decision"]["policy_checks"]
    assert {check["code"] for check in checks if not check["passed"]} == {"payee_mismatch", "amount_limit"}
    return invoice.id


@pytest.mark.parametrize(
    ("approved", "checks", "code", "says"),
    [
        (True, ["payee_mismatch"], "incomplete_review", "amount_limit"),
        (True, [], "incomplete_review", "amount_limit, payee_mismatch"),
        (True, ["payee_mismatch", "amount_limit", "made_up"], "invalid_review_scope", "check that does not exist"),
        (False, ["payee_mismatch"], "invalid_rejection_scope", "cannot accept problems"),
    ],
    ids=["one of two", "none of two", "a check that does not exist", "a rejection that also accepts"],
)
def test_a_review_that_does_not_match_the_checks_is_refused(runtime, escalated, approved, checks, code, says):
    review = {"reviewer": "Ana", "approved": approved, "note": "Reviewed", "acknowledged_checks": checks}
    with pytest.raises(WorkflowError) as refused:
        runtime["workflow"].approve(escalated, review)
    assert (refused.value.status_code, refused.value.code) == (422, code)
    assert says in str(refused.value)
    # Nothing is recorded, so the audit trail holds no approval or rejection that never applied.
    assert not runtime["store"].get_approval(escalated)
    assert runtime["workflow"].get_invoice(escalated)["state"] == "ESCALATED"


def test_a_review_of_every_check_is_accepted(runtime, escalated):
    review = {
        "reviewer": "Ana",
        "approved": True,
        "note": "Reviewed",
        "acknowledged_checks": ["payee_mismatch", "amount_limit"],
    }
    assert runtime["workflow"].approve(escalated, review)["state"] == "ELIGIBLE"


def test_a_rejected_invoice_is_not_looked_up_for_a_new_link(runtime, escalated, monkeypatch):
    rejection = {"reviewer": "Ana", "approved": False, "note": "Not ours", "acknowledged_checks": []}
    runtime["workflow"].approve(escalated, rejection)
    before = runtime["store"].get_invoice(escalated)

    def lookup(_invoice_id):
        raise AssertionError("a rejected invoice must not be matched to an accounting record")

    monkeypatch.setattr(runtime["accounting"], "import_invoice", lookup)
    with pytest.raises(WorkflowError) as refused:
        _link(runtime, escalated)
    assert refused.value.code == "rejected_by_reviewer"
    assert runtime["store"].get_invoice(escalated) == before


def test_a_second_capture_of_a_linked_payable_is_refused_before_it_is_changed(runtime, monkeypatch):
    first, second = _captured_invoice(runtime, number="CAPTURE-A"), _captured_invoice(runtime, number="CAPTURE-B")
    _link(runtime, first.id)

    def write(*_args, **_kwargs):
        raise AssertionError("the duplicate must be refused before anything is written")

    monkeypatch.setattr(runtime["store"], "update_invoice_record", write)
    with pytest.raises(WorkflowError) as refused:
        _link(runtime, second.id)
    assert refused.value.code == "duplicate_invoice_number"
