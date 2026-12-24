"""Two different people have to accept an invoice from a configured amount on."""

from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_approval_binding import _payable
from test_oidc_auth import desk as desk  # noqa: F401
from test_oidc_auth import reviewed_invoice, signed

from arc_payables import seed
from arc_payables.api import create_app
from arc_payables.policy import approvals_needed
from arc_payables.service import WorkflowError
from arc_payables.settings import Settings


def _flow(tmp_path, threshold, **extra):
    settings = Settings(
        _env_file=None,
        database_path=tmp_path / "db.sqlite3",
        max_invoice_usdc=Decimal(200),
        second_approver_from_usdc=threshold,
        **extra,
    )
    flow = create_app(settings=settings).state.workflow
    seed.seed_demo(flow.store)
    return flow


def _review(flow, invoice_id, reviewer, approved=True):
    checks = flow.get_invoice(invoice_id)["decision"]["policy_checks"]
    codes = [c["code"] for c in checks if c["requires_human"] and c["overridable"] and not c["passed"]]
    return flow.approve(
        invoice_id,
        {
            "reviewer": reviewer,
            "approved": approved,
            "note": "checked",
            "acknowledged_checks": codes if approved else [],
        },
    )


@pytest.fixture
def flow(tmp_path):
    return _flow(tmp_path, Decimal(300))


@pytest.fixture
def invoice_id(flow):
    invoice_id = _payable(flow, "PINV-TWO", 300)
    assert flow.evaluate(invoice_id)["state"] == "ESCALATED"
    return invoice_id


def test_one_approval_does_not_release_the_payment(flow, invoice_id):
    review = flow.get_invoice(invoice_id)["next_actions"][0]
    assert (review["approvals_needed"], review["approved_by"]) == (2, [])
    first = _review(flow, invoice_id, "Dana")
    assert first["state"] == "ESCALATED"
    assert "second person" in first["decision"]["reason"]
    assert first["next_actions"][0]["approved_by"] == ["Dana"]
    with pytest.raises(WorkflowError) as refused:
        flow.submit_payment(invoice_id)
    assert refused.value.code == "payment_not_eligible"
    assert flow.store.get_payment(invoice_id) is None

    second = _review(flow, invoice_id, "Kim")
    assert second["decision"]["action"] == "PAY_NOW"
    assert flow.submit_payment(invoice_id)["state"] == "ERP_RECORDED"


@pytest.mark.parametrize("again", ["Dana", " dana ", "DANA"])
def test_the_same_person_cannot_approve_twice(flow, invoice_id, again):
    _review(flow, invoice_id, "Dana")
    with pytest.raises(WorkflowError) as refused:
        _review(flow, invoice_id, again)
    assert refused.value.code == "second_approver_needed"
    assert len(flow.store.get_approval(invoice_id)) == 1


def test_two_records_of_one_person_still_count_once(flow, invoice_id):
    """Two requests at the same moment can both pass the check in approve(). The policy counts people."""
    _review(flow, invoice_id, "Dana")
    record = flow.store.get_approval(invoice_id)[0]
    flow.store.record_approval(invoice_id, {**record, "reviewer": "dana"})
    assert flow.evaluate(invoice_id)["state"] == "ESCALATED"


def test_both_have_to_accept_the_same_problems(flow, invoice_id):
    _review(flow, invoice_id, "Dana")
    record = flow.store.get_approval(invoice_id)[0]
    assert "amount_limit" in record["acknowledged_checks"]
    flow.store.record_approval(invoice_id, {**record, "reviewer": "Kim", "acknowledged_checks": ["amount_outlier"]})
    assert flow.evaluate(invoice_id)["state"] == "ESCALATED"


@pytest.mark.parametrize(
    "threshold, reviewers", [(None, ["Dana"]), (None, ["Dana", "Kim"]), (Decimal(300), ["Dana", "Kim", "Dana"])]
)
def test_a_problem_that_appears_later_does_not_undo_what_was_accepted(tmp_path, threshold, reviewers):
    """A reviewer can accept only what still fails, so a later approval names fewer problems."""
    flow = _flow(tmp_path, threshold)
    invoice_id = _payable(flow, "PINV-NEW-PROBLEM", 300)
    flow.evaluate(invoice_id)
    _review(flow, invoice_id, "Dana")
    flow.settings.min_reserve_usdc = Decimal(4900)  # The balance is 5,000, so paying 300 now breaches it.
    assert flow.evaluate(invoice_id)["state"] == "ESCALATED"
    for reviewer in reviewers[1:] or reviewers:
        result = _review(flow, invoice_id, reviewer)
    assert result["decision"]["action"] == "PAY_NOW"


def test_a_rejection_ends_the_first_approval(flow, invoice_id):
    _review(flow, invoice_id, "Dana")
    assert _review(flow, invoice_id, "Kim", approved=False)["rejected"]
    flow.reopen(invoice_id, {"reviewer": "Kim", "note": "looked again"})
    assert _review(flow, invoice_id, "Kim")["state"] == "ESCALATED", "Dana's approval is from before the rejection"
    assert _review(flow, invoice_id, "Dana")["decision"]["action"] == "PAY_NOW"


def test_a_changed_supplier_record_needs_both_again(flow, invoice_id):
    _review(flow, invoice_id, "Dana")
    supplier = flow.store.get_fixture("supplier", "SUP-ACME-001")
    flow.store.seed_fixture("supplier", "SUP-ACME-001", {**supplier, "name": "Acme Renamed"})
    flow.evaluate(invoice_id)
    assert _review(flow, invoice_id, "Kim")["state"] == "ESCALATED"
    assert _review(flow, invoice_id, "Dana")["decision"]["action"] == "PAY_NOW"


def test_below_the_amount_and_without_the_setting_one_reviewer_is_enough(tmp_path):
    for name, threshold, amount in (("below", Decimal(300), 299), ("off", None, 300)):
        (tmp_path / name).mkdir()
        flow = _flow(tmp_path / name, threshold)
        invoice_id = _payable(flow, "PINV-ONE", amount)
        assert flow.evaluate(invoice_id)["next_actions"][0]["approvals_needed"] == 1
        assert _review(flow, invoice_id, "Dana")["decision"]["action"] == "PAY_NOW"


def test_an_invoice_that_passes_every_check_needs_nobody(tmp_path):
    flow = _flow(tmp_path, Decimal(0))
    invoice_id = _payable(flow, "PINV-SMALL", 100)
    assert flow.evaluate(invoice_id)["decision"]["action"] == "PAY_NOW"


def test_turning_the_rule_on_stops_an_invoice_one_person_approved(tmp_path):
    flow = _flow(tmp_path, None)
    invoice_id = _payable(flow, "PINV-LATER", 300)
    flow.evaluate(invoice_id)
    assert _review(flow, invoice_id, "Dana")["decision"]["action"] == "PAY_NOW"
    flow.settings.second_approver_from_usdc = Decimal(300)
    with pytest.raises(WorkflowError) as refused:
        flow.submit_payment(invoice_id)
    assert refused.value.code == "payment_not_eligible"
    assert flow.store.get_payment(invoice_id) is None
    assert flow.get_invoice(invoice_id)["next_actions"][0]["approved_by"] == ["Dana"]


def test_an_amount_that_cannot_be_stated_in_usdc_counts_as_large():
    settings = Settings(_env_file=None, second_approver_from_usdc=Decimal(300))
    assert approvals_needed(settings, None) == 2
    assert [approvals_needed(settings, units * 10**6) for units in (299, 300)] == [1, 2]


def test_the_setting(monkeypatch):
    assert Settings(_env_file=None).second_approver_from_usdc is None
    monkeypatch.setenv("SECOND_APPROVER_FROM_USDC", "")
    assert Settings(_env_file=None).second_approver_from_usdc is None
    monkeypatch.setenv("SECOND_APPROVER_FROM_USDC", "0")
    assert Settings(_env_file=None).second_approver_from_units == 0
    monkeypatch.setenv("SECOND_APPROVER_FROM_USDC", "-1")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_with_sign_in_two_accounts_have_to_approve(desk):  # noqa: F811
    _, settings, provider = desk
    data = {**settings.model_dump(), "second_approver_from_usdc": Decimal(0)}
    with pytest.raises(ValidationError, match="two people with the approver role"):
        Settings(_env_file=None, **data)
    data["oidc_subject_roles"] = {**settings.oidc_subject_roles, "approver-2": ("approver",)}
    strict = Settings(_env_file=None, **data)
    pair = (create_app(settings=strict, oidc_client=provider.client()), strict, provider)
    invoice_id, body = reviewed_invoice(pair)
    first = signed(pair, "approver")
    path = f"/invoices/{invoice_id}/approval"
    assert first.post(path, json=body).json()["next_actions"][0]["approved_by"] == ["approver"]
    again = signed(pair, "approver").post(path, json=body)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "second_approver_needed")
    released = signed(pair, "approver-2").post(path, json=body).json()
    assert released["decision"]["action"] == "PAY_NOW"
    assert signed(pair, "payer").post(f"/invoices/{invoice_id}/payment").json()["state"] == "ERP_RECORDED"
    assert pair[0].state.store.verify_audit_chain()["ok"]


def test_setup_shows_the_setting_and_what_shared_keys_cannot_prove(tmp_path):
    app = create_app(
        settings=Settings(_env_file=None, database_path=tmp_path / "db.sqlite3", second_approver_from_usdc=Decimal(500))
    )
    limits = next(group for group in TestClient(app).get("/setup").json()["groups"] if "Limits" in str(group))
    assert any(row["env"] == "SECOND_APPROVER_FROM_USDC" and row["value"] == "500" for row in limits["requirements"])
    assert "one person could approve twice" in str(limits)


def test_setup_does_not_call_the_optional_setting_missing(tmp_path):
    for threshold, state in ((None, "not_needed"), (Decimal(0), "set")):
        settings = Settings(
            _env_file=None, database_path=tmp_path / f"{state}.sqlite3", second_approver_from_usdc=threshold
        )
        body = TestClient(create_app(settings=settings)).get("/setup").json()
        rows = {row["env"]: row for group in body["groups"] for row in group["requirements"]}
        assert rows["SECOND_APPROVER_FROM_USDC"]["state"] == state
        assert body["ready"] is True
