"""Taking a rejection back is a reviewer's act, whichever way the request comes in."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from arc_payables import live_run
from arc_payables.auth import MUTATIONS, ROLE_PERMISSIONS
from arc_payables.live_run import PreflightResult
from arc_payables.service import ReviewerRevoked, WorkflowError

TOKEN = {"X-Approval-Token": "reviewer-token"}
REJECT = {"reviewer": "Ana", "approved": False, "note": "Not ours", "acknowledged_checks": []}
REOPEN = {"reviewer": "Ana", "note": "The order was found"}


@pytest.fixture
def rejected(runtime):
    """An invoice over the limit, rejected by a reviewer. Raising the limit afterwards makes it payable."""
    runtime["settings"].approval_token = TOKEN["X-Approval-Token"]
    runtime["settings"].max_invoice_usdc = Decimal("1")
    client, invoice_id = runtime["client"], runtime["legitimate_id"]
    assert client.post(f"/invoices/{invoice_id}/evaluate").json()["state"] == "ESCALATED"
    assert client.post(f"/invoices/{invoice_id}/approval", json=REJECT, headers=TOKEN).json()["rejected"] is True
    runtime["settings"].max_invoice_usdc = Decimal("100000")
    return runtime


def test_only_a_reviewer_takes_a_rejection_back(rejected):
    client, base = rejected["client"], f"/invoices/{rejected['legitimate_id']}"

    refused = client.post(f"{base}/evaluate")
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "rejected_by_reviewer")
    assert client.post(f"{base}/reopen", json=REOPEN).status_code == 401
    assert client.post(f"{base}/reopen", json=REOPEN, headers={"X-Approval-Token": "wrong"}).status_code == 401
    assert client.post(f"{base}/payment").status_code == 409
    assert client.get(base).json()["rejected"] is True

    reopened = client.post(f"{base}/reopen", json=REOPEN, headers=TOKEN)

    assert (reopened.status_code, reopened.json()["state"]) == (200, "ELIGIBLE")
    events = client.get(f"{base}/events").json()
    (event,) = [event for event in events if event["type"] == "HUMAN_REOPENED"]
    assert event["payload"] == {"reviewer": "Ana", "note": "The order was found"}
    assert rejected["store"].verify_audit_chain()["ok"]


def test_reopening_needs_a_reason_and_a_rejection(rejected):
    client, base = rejected["client"], f"/invoices/{rejected['legitimate_id']}"
    assert client.post(f"{base}/reopen", json={"reviewer": "Ana"}, headers=TOKEN).status_code == 422
    assert client.post(f"{base}/reopen", json={"note": "x"}, headers=TOKEN).status_code == 422
    assert client.post("/invoices/unknown/reopen", json=REOPEN, headers=TOKEN).status_code == 404
    assert client.post(f"{base}/reopen", json=REOPEN, headers=TOKEN).status_code == 200

    again = client.post(f"{base}/reopen", json=REOPEN, headers=TOKEN)

    assert (again.status_code, again.json()["error"]["code"]) == (409, "not_rejected")
    events = client.get(f"{base}/events").json()
    assert len([event for event in events if event["type"] == "HUMAN_REOPENED"]) == 1


def test_a_reopening_whose_checks_cannot_run_leaves_the_rejection_in_place(rejected, monkeypatch):
    client, workflow, invoice_id = rejected["client"], rejected["workflow"], rejected["legitimate_id"]
    base = f"/invoices/{invoice_id}"
    before = client.get(base).json()

    def unreachable(*_args):
        raise RuntimeError("ERPNext does not answer")

    with monkeypatch.context() as patched:
        patched.setattr(workflow, "_load_context", unreachable)
        failed = client.post(f"{base}/reopen", json=REOPEN, headers=TOKEN)
    assert (failed.status_code, failed.json()["error"]["code"]) == (503, "evidence_unavailable")
    assert client.get(base).json() == before and before["rejected"] is True
    assert workflow.recheck_case(invoice_id)["changed"] is False
    assert client.post(f"{base}/payment").status_code == 409

    finished = client.post(f"{base}/reopen", json=REOPEN, headers=TOKEN)

    assert (finished.status_code, finished.json()["state"]) == (200, "ELIGIBLE")
    events = [event["type"] for event in client.get(f"{base}/events").json()]
    assert events.count("HUMAN_REOPENED") == 1


def test_a_second_rejection_while_the_checks_run_is_not_taken_back(rejected, monkeypatch):
    workflow, invoice_id = rejected["workflow"], rejected["legitimate_id"]
    load = workflow._load_context

    def rejected_again(invoice):
        context = load(invoice)
        workflow.store.record_approval(
            invoice_id, {**REJECT, "note": "Still not ours"}, rejected=workflow.store.get_decision(invoice_id)
        )
        return context

    monkeypatch.setattr(workflow, "_load_context", rejected_again)
    with pytest.raises(WorkflowError) as refused:
        workflow.reopen(invoice_id, REOPEN)

    assert (refused.value.status_code, refused.value.code) == (409, "invoice_changed")
    assert workflow.rejected(invoice_id)


@pytest.mark.parametrize("fails", [False, True])
def test_an_evaluation_from_before_the_rejection_does_not_replace_the_reopened_result(runtime, monkeypatch, fails):
    """It decides to pay, and before it is stored a reviewer rejects the invoice and reopens it."""
    settings, workflow, invoice_id = runtime["settings"], runtime["workflow"], runtime["legitimate_id"]
    settings.max_invoice_usdc = Decimal("1")
    assert workflow.evaluate(invoice_id)["state"] == "ESCALATED"
    settings.max_invoice_usdc = Decimal("100000")
    decide = workflow._decide_now

    def slow(invoice, context):
        decision = decide(invoice, context)
        assert decision.action == "PAY_NOW"
        monkeypatch.setattr(workflow, "_decide_now", decide)
        settings.max_invoice_usdc = Decimal("1")
        workflow.approve(invoice_id, REJECT)
        assert workflow.reopen(invoice_id, REOPEN)["state"] == "ESCALATED"
        if fails:
            raise RuntimeError("the planner did not answer")
        return decision

    monkeypatch.setattr(workflow, "_decide_now", slow)
    if fails:
        with pytest.raises(WorkflowError):
            workflow.evaluate(invoice_id)
    else:
        workflow.evaluate(invoice_id)

    assert workflow.get_invoice(invoice_id)["state"] == "ESCALATED"
    assert runtime["store"].get_decision(invoice_id)["action"] == "ESCALATE"


@pytest.fixture
def escalated(runtime):
    """An invoice over the limit, and the approval that releases it."""
    runtime["settings"].max_invoice_usdc = Decimal("1")
    checks = runtime["workflow"].evaluate(runtime["legitimate_id"])["decision"]["policy_checks"]
    codes = [check["code"] for check in checks if not check["passed"]]
    return {**runtime, "approval": {**REJECT, "approved": True, "note": "Agreed", "acknowledged_checks": codes}}


def test_an_evaluation_an_approval_overtook_counts_when_the_approvals_own_one_failed(escalated, monkeypatch):
    workflow, invoice_id = escalated["workflow"], escalated["legitimate_id"]
    decide = workflow._decide_now

    def unreachable(*_args):
        raise RuntimeError("ERPNext does not answer")

    def slow(invoice, context):
        decision = decide(invoice, context)
        monkeypatch.setattr(workflow, "_decide_now", decide)
        with monkeypatch.context() as patched:
            patched.setattr(workflow, "_load_context", unreachable)
            with pytest.raises(WorkflowError):
                workflow.approve(invoice_id, escalated["approval"])
        assert workflow.get_invoice(invoice_id)["state"] == "NEEDS_RECONCILIATION"
        return decision

    monkeypatch.setattr(workflow, "_decide_now", slow)

    assert workflow.evaluate(invoice_id)["state"] == "ELIGIBLE"


@pytest.mark.parametrize("fails", [False, True])
def test_an_approval_right_before_an_evaluation_starts_does_not_leave_it_checking(escalated, monkeypatch, fails):
    workflow, store, invoice_id = escalated["workflow"], escalated["store"], escalated["legitimate_id"]
    set_state = store.set_state

    def unreachable(*_args):
        raise RuntimeError("ERPNext does not answer")

    def approved_first(*args, **kwargs):
        monkeypatch.setattr(store, "set_state", set_state)
        assert workflow.approve(invoice_id, escalated["approval"])["state"] == "ELIGIBLE"
        if fails:
            monkeypatch.setattr(workflow, "_load_context", unreachable)
        set_state(*args, **kwargs)

    monkeypatch.setattr(store, "set_state", approved_first)
    if fails:
        with pytest.raises(WorkflowError):
            workflow.evaluate(invoice_id)
    else:
        workflow.evaluate(invoice_id)

    assert store.get_state(invoice_id) == ("NEEDS_RECONCILIATION" if fails else "ELIGIBLE")


def test_an_evaluation_a_review_overtook_says_when_the_evidence_cannot_be_read(escalated, monkeypatch):
    workflow, store, invoice_id = escalated["workflow"], escalated["store"], escalated["legitimate_id"]
    decide = workflow._decide_now

    def unreachable(*_args):
        raise RuntimeError("ERPNext does not answer")

    def slow(invoice, context):
        decision = decide(invoice, context)
        monkeypatch.setattr(workflow, "_decide_now", decide)
        assert workflow.approve(invoice_id, escalated["approval"])["state"] == "ELIGIBLE"
        monkeypatch.setattr(workflow, "_load_context", unreachable)
        return decision

    monkeypatch.setattr(workflow, "_decide_now", slow)
    with pytest.raises(WorkflowError) as failed:
        workflow.evaluate(invoice_id)

    assert (failed.value.status_code, failed.value.code) == (503, "evidence_unavailable")
    # The result of the approval stands, and not the one from before it.
    assert store.get_state(invoice_id) == "ELIGIBLE"
    assert store.get_decision(invoice_id)["action"] == "PAY_NOW"


def test_a_late_evaluation_of_an_invoice_paid_meanwhile_reads_no_more_evidence(escalated, monkeypatch):
    workflow, store, invoice_id = escalated["workflow"], escalated["store"], escalated["legitimate_id"]
    decide = workflow._decide_now

    def unreachable(*_args):
        raise RuntimeError("ERPNext does not answer")

    def slow(invoice, context):
        decision = decide(invoice, context)
        monkeypatch.setattr(workflow, "_decide_now", decide)
        assert workflow.approve(invoice_id, escalated["approval"])["state"] == "ELIGIBLE"
        workflow.submit_payment(invoice_id)
        assert store.get_state(invoice_id) == "ERP_RECORDED"
        monkeypatch.setattr(workflow, "_load_context", unreachable)
        return decision

    monkeypatch.setattr(workflow, "_decide_now", slow)
    assert workflow.evaluate(invoice_id)["state"] == "ERP_RECORDED"
    assert store.get_state(invoice_id) == "ERP_RECORDED"
    assert store.get_decision(invoice_id)["action"] == "PAY_NOW"


def test_a_payment_request_records_the_problem_it_found_although_a_review_overtook_it(escalated, monkeypatch):
    workflow, store, invoice_id = escalated["workflow"], escalated["store"], escalated["legitimate_id"]
    escalated["settings"].max_invoice_usdc = Decimal("100000")
    assert workflow.evaluate(invoice_id)["state"] == "ELIGIBLE"
    load = workflow._load_context

    def overtaken(invoice):
        monkeypatch.setattr(workflow, "_load_context", load)
        escalated["settings"].max_invoice_usdc = Decimal("1")
        assert workflow.evaluate(invoice_id)["state"] == "ESCALATED"
        assert workflow.approve(invoice_id, escalated["approval"])["state"] == "ELIGIBLE"
        supplier = store.get_supplier_fixture(invoice.supplier_id)
        store.seed_fixture("supplier", invoice.supplier_id, {**supplier, "wallet_verified": False})
        return load(invoice)

    monkeypatch.setattr(workflow, "_load_context", overtaken)
    with pytest.raises(WorkflowError) as refused:
        workflow.submit_payment(invoice_id)

    assert refused.value.status_code == 409
    assert store.get_payment(invoice_id) is None
    assert store.get_state(invoice_id) == "HELD"
    assert store.case_row(invoice_id)["status"] == "open"


def test_linking_does_not_take_a_rejection_back(rejected):
    store, invoice_id = rejected["store"], rejected["legitimate_id"]
    linked = store.get_invoice(invoice_id)
    store.update_invoice_record(replace(linked, purchase_invoice_id=None), "TEST_UNLINKED")

    body = {"purchase_invoice_id": linked.purchase_invoice_id, "reviewer": "Ana"}
    refused = rejected["client"].post(f"/invoices/{invoice_id}/link", json=body, headers=TOKEN)

    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "rejected_by_reviewer")
    assert store.get_invoice(invoice_id).purchase_invoice_id is None


def test_a_rejection_during_the_accounting_read_keeps_the_invoice_the_reviewer_judged(rejected, monkeypatch):
    store, workflow, invoice_id = rejected["store"], rejected["workflow"], rejected["legitimate_id"]
    rejected["settings"].max_invoice_usdc = Decimal("1")
    assert workflow.reopen(invoice_id, REOPEN)["state"] == "ESCALATED"
    judged = store.get_invoice(invoice_id)
    payable = store.get_fixture("erp_payable", judged.purchase_invoice_id)
    store.seed_fixture("erp_payable", "PINV-OTHER", {**payable, "invoice_id": "PINV-OTHER", "due_date": "2030-01-01"})
    read = workflow.accounting.import_invoice

    def rejected_meanwhile(external_id):
        workflow.approve(invoice_id, REJECT)
        return read(external_id)

    monkeypatch.setattr(workflow.accounting, "import_invoice", rejected_meanwhile)
    with pytest.raises(WorkflowError) as refused:
        workflow.link_to_purchase_invoice(invoice_id, "PINV-OTHER", "Ana")

    assert refused.value.code == "rejected_by_reviewer"
    assert store.get_invoice(invoice_id) == judged


def test_the_next_action_names_the_reviewer_step_and_not_an_evaluation(rejected):
    actions = rejected["client"].get(f"/invoices/{rejected['legitimate_id']}").json()["next_actions"]
    assert [action["action"] for action in actions] == ["review", "reopen"]
    assert actions[-1]["requires_human_token"] is True


def test_the_payment_command_refuses_a_rejected_invoice_without_a_traceback(rejected, monkeypatch, capsys):
    monkeypatch.setattr(live_run, "get_settings", lambda: rejected["settings"])
    monkeypatch.setattr(live_run, "create_app", lambda settings: rejected["client"].app)
    monkeypatch.setattr(live_run, "preflight", lambda *_args: PreflightResult(ok=True))
    monkeypatch.setattr("sys.argv", ["arc-payables-live-run", "--invoice", rejected["legitimate_id"], "--confirm"])

    with pytest.raises(SystemExit) as stopped:
        live_run.main()

    assert stopped.value.code == 1
    assert "A reviewer rejected this invoice" in capsys.readouterr().out
    assert rejected["store"].get_payment(rejected["legitimate_id"]) is None


def test_with_individual_sign_in_only_the_approver_role_reopens():
    assert [role for role, granted in ROLE_PERMISSIONS.items() if MUTATIONS["reopen"] in granted] == ["approver"]


def test_a_reviewer_whose_access_ended_cannot_reopen(rejected, monkeypatch):
    workflow, invoice_id = rejected["workflow"], rejected["legitimate_id"]

    def revoked(*_args):
        raise ReviewerRevoked("revoked")

    monkeypatch.setattr(workflow.store, "_auth_assert_not_revoked", revoked)
    review = {**REOPEN, "reviewer_identity": {"issuer": "i", "subject": "s"}}
    with pytest.raises(Exception, match="reviewer access was removed"):
        workflow.reopen(invoice_id, review)
    assert workflow.rejected(invoice_id)
