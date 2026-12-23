"""The exact limits of a worker pass: its action budget, its waiting times and how much it writes down."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from test_worker_planning import _autopay, _queue

from arc_payables import worker
from arc_payables.domain import WorkflowState, utcnow
from arc_payables.service import WorkflowError

SEVEN = [f"id-{number}" for number in range(7)]


def _fails(*_args, **_kwargs):
    raise RuntimeError("broken")


def _declines(*_args, **_kwargs):
    raise WorkflowError(409, "declined", "no")


def _recheck(workflow, remaining: int = 25):
    return worker._recheck_cases(workflow, remaining, None, [], [])


def test_open_cases_stay_inside_the_action_budget(runtime, monkeypatch):
    workflow, checked = runtime["workflow"], []
    monkeypatch.setattr(workflow, "invoices_to_catch_up", lambda: SEVEN[:3])
    monkeypatch.setattr(workflow, "recheck_case", lambda invoice_id: checked.append(invoice_id) or {"changed": False})
    step = _recheck(workflow, 2)
    assert checked == SEVEN[:2]
    assert (step.examined, step.detail["deferred"]) == (3, 1)


def test_a_blocked_invoice_is_not_evaluated_again_without_an_action_left(tmp_path):
    _, store, workflow, _, discount, overdue = _queue(tmp_path)
    workflow.settings.max_invoice_usdc = Decimal("10")
    step = _autopay(workflow, max_actions=0)
    assert "reevaluated" not in step.detail
    assert {store.get_state(invoice.id) for invoice in (discount, overdue)} == {WorkflowState.ELIGIBLE.value}


def test_a_retry_is_due_in_the_second_it_was_scheduled_for():
    now = utcnow()
    scheduled = {"erp_next_attempt_at": now.isoformat()}
    assert worker._backoff_remaining(scheduled, now - timedelta(seconds=1)) == 1
    assert worker._backoff_remaining(scheduled, now) is None


def test_an_unfinished_submission_is_due_exactly_when_its_lease_ends(runtime, monkeypatch):
    workflow, payment = runtime["workflow"], {"confirmation_status": "SUBMITTING"}
    lease = runtime["settings"].payment_resume_after_seconds
    for age, due in ((lease - 1, False), (lease, True)):
        monkeypatch.setattr(workflow.store, "payment_age_seconds", lambda _invoice_id, age=age: age)
        assert worker._resume_due(workflow, "any", payment) is due


def test_a_treasury_exactly_at_its_reserve_is_not_below_it(runtime):
    runtime["workflow"].settings.min_reserve_usdc = 5000
    step = worker._observe(runtime["workflow"])
    assert step.detail["headroom_usdc"] == 0
    assert "warning" not in step.detail


def test_a_pass_writes_down_five_failed_repairs_and_counts_them_all(runtime, monkeypatch):
    store = runtime["store"]
    invoices = [(SimpleNamespace(id=invoice_id), "NEEDS_RECONCILIATION") for invoice_id in SEVEN]
    monkeypatch.setattr(store, "list_invoices", lambda: invoices)
    monkeypatch.setattr(store, "get_payment", lambda _invoice_id: {"confirmation_status": "UNCERTAIN"})
    monkeypatch.setattr(runtime["workflow"], "reconcile_payment", _fails)
    step = worker.run_pass(runtime["workflow"], rescreen=False).steps[0]
    assert (step.name, step.failed, len(step.detail["errors"])) == ("reconcile", 7, 5)


@pytest.mark.parametrize(
    "answer,count,listed", [(_fails, "failed", "errors"), (lambda _id: {"changed": True}, "acted", "rechecked")]
)
def test_a_pass_writes_down_five_cases_and_counts_them_all(runtime, monkeypatch, answer, count, listed):
    monkeypatch.setattr(runtime["workflow"], "invoices_to_catch_up", lambda: SEVEN)
    monkeypatch.setattr(runtime["workflow"], "recheck_case", answer)
    step = _recheck(runtime["workflow"])
    assert (getattr(step, count), len(step.detail[listed])) == (7, 5)


@pytest.mark.parametrize("answer,count,listed", [(_fails, "failed", "errors"), (_declines, "skipped", "declined")])
def test_a_pass_writes_down_five_payables_it_could_not_take_in(runtime, monkeypatch, answer, count, listed):
    monkeypatch.setattr(runtime["accounting"], "list_open_payables", lambda: SEVEN)
    monkeypatch.setattr(runtime["workflow"], "import_invoice", answer)
    step = worker._intake(runtime["workflow"], 25)
    assert (getattr(step, count), len(step.detail[listed])) == (7, 5)


@pytest.mark.parametrize("answer,count,listed", [(_fails, "failed", "errors"), (None, "acted", "reconsidered")])
def test_a_pass_writes_down_five_invoices_that_came_due(runtime, monkeypatch, answer, count, listed):
    invoice = replace(runtime["store"].get_invoice(runtime["legitimate_id"]), due_date=date.today())
    waiting = [(replace(invoice, id=invoice_id), WorkflowState.WAITING.value) for invoice_id in SEVEN]
    monkeypatch.setattr(runtime["workflow"], "evaluate", answer or (lambda *_args, **_kwargs: {}))
    step = worker.StepReport(name="intake")
    worker._reconsider(runtime["workflow"], step, 25, waiting)
    assert (getattr(step, count), len(step.detail[listed])) == (7, 5)
