"""A payment left mid-submission by a crash is picked up again, but not while it is in flight.

The authorization is written before the provider is called. A process that dies between the two
leaves a record that says SUBMITTING or a stage name, and nothing else ever looks at it: the queue
stops behind it because new spending waits for pending settlements.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest

from arc_payables import worker
from arc_payables.domain import WorkflowState, utcnow


class Crash(BaseException):
    """Stands in for the process dying: nothing in the service catches it."""


def _crash_during_submission(runtime) -> str:
    invoice_id = runtime["legitimate_id"]
    runtime["workflow"].evaluate(invoice_id)
    provider = runtime["payment"]
    real = provider.submit_authorized

    def die(*_args, **_kwargs):
        raise Crash()

    provider.submit_authorized = die
    with pytest.raises(Crash):
        runtime["workflow"].submit_payment(invoice_id)
    provider.submit_authorized = real
    return invoice_id


def _age_payment(runtime, invoice_id: str, seconds: int) -> None:
    with closing(sqlite3.connect(runtime["store"].path)) as connection, connection:
        connection.execute(
            "UPDATE payments SET updated_at=? WHERE invoice_id=?",
            ((utcnow() - timedelta(seconds=seconds)).isoformat(), invoice_id),
        )


def test_a_payment_a_crash_left_submitting_is_resumed(runtime):
    invoice_id = _crash_during_submission(runtime)
    assert runtime["store"].get_payment(invoice_id)["confirmation_status"] == "SUBMITTING"
    _age_payment(runtime, invoice_id, runtime["settings"].payment_resume_after_seconds + 1)

    report = worker.run_pass(runtime["workflow"])

    assert next(step for step in report.steps if step.name == "reconcile").acted == 1
    assert runtime["store"].get_payment(invoice_id)["confirmation_status"] == "CONFIRMED"
    assert runtime["store"].get_state(invoice_id) == WorkflowState.ERP_RECORDED.value


def test_a_submission_still_in_flight_is_left_alone(runtime):
    """Another process may be waiting on the provider right now; a second send must not race it."""
    invoice_id = _crash_during_submission(runtime)
    calls = runtime["payment"].submission_calls

    report = worker.run_pass(runtime["workflow"])

    assert next(step for step in report.steps if step.name == "reconcile").acted == 0
    assert runtime["store"].get_payment(invoice_id)["confirmation_status"] == "SUBMITTING"
    assert runtime["payment"].submission_calls == calls


@pytest.mark.parametrize("status", ["NOT_SUBMITTED", "APPROVE_SUBMITTED", "GUARD_SUBMITTED"])
def test_every_unfinished_submission_status_is_resumable_once_stale(runtime, status):
    invoice_id = _crash_during_submission(runtime)
    runtime["store"].update_payment(
        invoice_id, {"confirmation_status": status}, WorkflowState.SUBMITTED.value, "TEST_SETUP"
    )
    _age_payment(runtime, invoice_id, runtime["settings"].payment_resume_after_seconds + 1)

    worker.run_pass(runtime["workflow"])

    assert runtime["store"].get_payment(invoice_id)["confirmation_status"] == "CONFIRMED"
