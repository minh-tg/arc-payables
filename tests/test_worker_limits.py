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


def _bills(runtime, monkeypatch, names, accepts=lambda _name: False):
    """A ledger with these open bills, of which the app takes in only some. Returns the names it asked for."""
    tried = []

    def take_in(external_id, _key):
        tried.append(external_id)
        if not accepts(external_id):
            raise WorkflowError("accounting_read_failed", "no rate for CAD", 409)
        return replace(runtime["store"].get_invoice(runtime["legitimate_id"]), id=external_id), True

    monkeypatch.setattr(runtime["accounting"], "list_open_payables", lambda: names)
    monkeypatch.setattr(runtime["workflow"], "import_invoice", take_in)
    monkeypatch.setattr(runtime["workflow"], "evaluate", lambda *_args, **_kwargs: {})
    return tried


def test_bills_that_are_declined_every_time_do_not_hide_the_ones_after_them(runtime, monkeypatch):
    names = [f"CAD-{number:03}" for number in range(120)] + ["GOOD"]
    tried = _bills(runtime, monkeypatch, names, accepts=lambda name: name == "GOOD")
    steps = [worker._intake(runtime["workflow"], 25) for _ in range(3)]
    assert tried[:121] == names
    assert [step.acted for step in steps] == [0, 0, 1]
    assert steps[0].detail["deferred"] == 71
    # The third pass went round to the start again and stopped at the same limit.
    assert len(tried) == 151


def test_the_place_to_go_on_survives_a_busy_pass_and_a_paid_bill(runtime, monkeypatch):
    names = [f"CAD-{number:03}" for number in range(120)]
    tried = _bills(runtime, monkeypatch, names)
    worker._intake(runtime["workflow"], 25)
    worker._intake(runtime["workflow"], 0)  # earlier steps used every action
    names.remove("CAD-049")  # the last one tried was paid in ERPNext
    worker._intake(runtime["workflow"], 25)
    assert tried[50:] == [f"CAD-{number:03}" for number in range(50, 100)]


def test_a_pass_that_tried_every_bill_starts_from_the_front_again(runtime, monkeypatch):
    tried = _bills(runtime, monkeypatch, ["CAD-1", "CAD-2"])
    for _ in range(2):
        worker._intake(runtime["workflow"], 25)
    assert tried == ["CAD-1", "CAD-2"] * 2


@pytest.mark.parametrize(("autopay", "taken_in", "left_for_payments"), [(True, 13, 12), (False, 25, None)])
def test_a_long_list_of_new_bills_leaves_actions_for_payments(
    runtime, monkeypatch, autopay, taken_in, left_for_payments
):
    _bills(runtime, monkeypatch, [f"NEW-{number}" for number in range(500)], accepts=lambda _name: True)
    given = []
    monkeypatch.setattr(
        worker,
        "_autopay",
        lambda _workflow, _invoices, remaining: given.append(remaining) or worker.StepReport(name="autopay"),
    )
    report = worker.run_pass(runtime["workflow"], intake=True, autopay=autopay, rescreen=False, max_actions=25)
    assert next(step for step in report.steps if step.name == "intake").acted == taken_in
    assert given == ([left_for_payments] if autopay else [])


def test_an_invoice_that_came_due_goes_before_new_bills(runtime, monkeypatch):
    _bills(runtime, monkeypatch, [f"NEW-{number}" for number in range(5)], accepts=lambda _name: True)
    due = replace(runtime["store"].get_invoice(runtime["legitimate_id"]), due_date=date.today())
    monkeypatch.setattr(runtime["store"], "list_invoices", lambda: [(due, WorkflowState.WAITING.value)])
    step = worker._intake(runtime["workflow"], 1)
    assert [item["invoice_id"] for item in step.detail["reconsidered"]] == [due.id]
    assert (step.acted, step.detail["deferred"]) == (1, 5)
