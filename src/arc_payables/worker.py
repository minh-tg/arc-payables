"""The background pass: what happens when nobody is asking.

Every other entry point in this project is a person or a test calling something. This is the part
that runs on a timer, and it exists because five things otherwise wait forever:

* a settlement whose confirmation never came back stays unconfirmed,
* a confirmed payment the ledger rejected stays unrecorded,
* a payable that arrived before its due date stays parked once the date arrives,
* a screening taken months ago stays at its old risk tier,
* a held invoice whose source record is corrected is never looked at again.

A pass does the work it can do without a decision, records what it did, and stops. It never approves
anything, and by default it never starts a payment either: paying unattended is opt-in, because that
is a policy an operator should state rather than inherit.

Isolation is the point. One invoice that raises must not stop the other nine, one broken step must
not stop the pass, and a failing pass must not stop the loop. A worker that dies on its first bad
row is worse than no worker, because the operator believes it is running.
"""

from __future__ import annotations

import json
import signal
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .domain import DecisionAction, utcnow
from .service import CONTRACT_REFUSALS, APWorkflow, WorkflowError, intake_key

MAX_ERROR_CHARS = 200
"""Errors go into a database column and a metric label, so they are truncated rather than trusted."""

RESUMABLE_CONFIRMATIONS = {"UNCERTAIN", "PENDING", "UNAVAILABLE", "HASH_MISSING", "EXPIRED_NO_RETRY"}
"""Settled states that are not final. `submit_payment` resumes these without re-authorizing.

`UNAVAILABLE` means the provider could not be asked, and `HASH_MISSING` that it answered without a
hash. Both are conditions that pass, and asking the provider again is the only thing that repairs
either, so leaving them out of this set left them for a human to retry by hand. Neither can resend a
payment: an unreachable provider raises before the resend branch, and a confirmed result with no
hash stops there too.

`EXPIRED_NO_RETRY` is a record parked by an earlier release. Resuming it closes it as failed once
its permit is past the expiry margin and still unused, which is what that release could not do.
"""

UNFINISHED_SUBMISSIONS = {
    "NOT_SUBMITTED",
    "SUBMITTING",
    "APPROVE_RESET_SUBMITTED",
    "APPROVE_SUBMITTED",
    "GUARD_SUBMITTED",
}
"""Statuses written while a submission is in progress. A process that dies there leaves them behind.

They are resumed only once the record has been still for `payment_resume_after_seconds`, because a
live request may be waiting on the provider. Resuming inspects first, and a resend reuses the same
permit and provider idempotency keys, so the guard's replay check refuses a second settlement.
"""


@dataclass
class StepReport:
    """What one step of a pass did."""

    name: str
    examined: int = 0
    acted: int = 0
    failed: int = 0
    skipped: int = 0
    detail: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.failed == 0 and self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "examined": self.examined,
            "acted": self.acted,
            "failed": self.failed,
            "skipped": self.skipped,
            "detail": self.detail,
            "error": self.error,
        }


@dataclass
class PassReport:
    """What a whole pass did, and whether it finished cleanly."""

    started_at: datetime
    finished_at: datetime
    steps: list[StepReport]
    stopped_reason: str | None = None
    alerts: list[dict[str, Any]] = field(default_factory=list)
    alert_delivery: list[dict[str, Any]] = field(default_factory=list)

    @property
    def failed_steps(self) -> list[StepReport]:
        return [step for step in self.steps if not step.ok]

    @property
    def outcome(self) -> str:
        if self.stopped_reason:
            return "failed"
        return "ok" if not self.failed_steps else "degraded"

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "outcome": self.outcome,
            "stopped_reason": self.stopped_reason,
            "steps": [step.to_dict() for step in self.steps],
            "alerts": self.alerts,
            "alert_delivery": self.alert_delivery,
        }

    def summary_line(self) -> str:
        parts = [
            f"{step.name}={step.acted}/{step.examined}" + (f" ({step.failed} failed)" if step.failed else "")
            for step in self.steps
        ]
        return f"pass {self.outcome}: " + ", ".join(parts)


def _bounded(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {exc}"
    return text[:MAX_ERROR_CHARS]


def run_pass(
    workflow: APWorkflow,
    *,
    autopay: bool = False,
    intake: bool = False,
    rescreen: bool = True,
    max_actions: int = 25,
    alerts_sink: Any | None = None,
    now: Callable[[], datetime] = utcnow,
) -> PassReport:
    """Run one pass over every invoice, then the standing jobs. Never raises for one bad row."""
    started = now()
    report = PassReport(started_at=started, finished_at=started, steps=[])
    case_alerts: list[dict[str, Any]] = []
    case_delivery: list[dict[str, Any]] = []

    try:
        invoices = workflow.store.list_invoices()
    except Exception as exc:
        report.stopped_reason = f"could not read invoices: {_bounded(exc)}"
        report.finished_at = now()
        _record(workflow, report)
        return report

    remaining = max_actions
    for step_name, needs_action, handler in (
        ("reconcile", _needs_reconcile, _reconcile_payment),
        ("writeback", _needs_writeback, _retry_writeback),
    ):
        step = StepReport(name=step_name)
        for invoice, state in invoices:
            payment = workflow.store.get_payment(invoice.id)
            if payment is None:
                continue
            waiting = _backoff_remaining(payment, now())
            if waiting is not None:
                step.detail["waiting"] = step.detail.get("waiting", 0) + 1
                step.detail.setdefault("waiting_until", []).append(
                    {"invoice_id": invoice.id, "seconds": waiting, "attempts": int(payment.get("erp_attempts") or 0)}
                )
                continue
            if not needs_action(payment, state):
                step.skipped += 1
                continue
            if step_name == "reconcile" and not _resume_due(workflow, invoice.id, payment):
                step.detail["in_flight"] = step.detail.get("in_flight", 0) + 1
                continue
            step.examined += 1
            if remaining <= 0:
                step.detail["deferred"] = step.detail.get("deferred", 0) + 1
                continue
            try:
                handler(workflow, invoice)
                remaining -= 1
                step.acted += 1
            except WorkflowError as exc:
                # A workflow refusal is an answer, not a fault: the invoice was already settled, or
                # is being written by someone else right now.
                step.failed += 1
                step.detail.setdefault("refusals", {})
                step.detail["refusals"][exc.code] = step.detail["refusals"].get(exc.code, 0) + 1
            except Exception as exc:
                step.failed += 1
                step.detail.setdefault("errors", [])
                if len(step.detail["errors"]) < 5:
                    step.detail["errors"].append({"invoice_id": invoice.id, "error": _bounded(exc)})
        if step_name == "writeback":
            remaining = _book_failed_fees(workflow, step, remaining)
        report.steps.append(step)

    report.steps.append(_recheck_cases(workflow, remaining, alerts_sink, case_alerts, case_delivery))

    if intake:
        # Discovery runs before autopay so a payable found in this pass can be decided and paid in
        # the same one, and always after the two repair steps, which owe nothing to the queue.
        # With autopay on it gets half of the actions, or a long list of new bills would hold up payments.
        intake_step = _intake(workflow, remaining - remaining // 2 if autopay else remaining)
        report.steps.append(intake_step)
        remaining -= intake_step.acted
        # Intake adds invoices, so autopay reads the queue again rather than the pre-intake list.
        invoices = workflow.store.list_invoices()

    if autopay:
        if workflow.settings.network.name == "mainnet" and not workflow.settings.worker_mainnet_autopay:
            # Refused as a failed step, not skipped, so the pass reports degraded and alerts fire.
            report.steps.append(
                StepReport(
                    name="autopay",
                    error="autopay on Arc mainnet needs WORKER_MAINNET_AUTOPAY=true as well as WORKER_AUTOPAY; nothing was paid",
                )
            )
        else:
            report.steps.append(_autopay(workflow, invoices, remaining))

    if rescreen:
        report.steps.append(_rescreen(workflow))

    report.steps.append(_observe(workflow))
    # Read before the comparison. The public node limits requests, and the comparison may use up what it allows:
    # the alert about a low balance must not depend on what is left.
    snapshot = _snapshot(workflow, report)
    comparison = _compare(workflow)
    if comparison is not None:
        report.steps.append(comparison)

    report.finished_at = now()
    _raise_alerts(workflow, report, snapshot, alerts_sink)
    report.alerts.extend(case_alerts)
    report.alert_delivery.extend(case_delivery)
    _record(workflow, report)
    return report


def _deliver_case_alerts(
    workflow: APWorkflow,
    step: StepReport,
    sink: Any | None,
    alerts: list[dict[str, Any]],
    delivery: list[dict[str, Any]],
) -> None:
    """Tell someone about open cases nobody has been told about, through the pass's own sink.

    The attempt is recorded on the case, so a repeated pass sends nothing. With no destination
    configured nothing is attempted and nothing is written: the case stays pending, and a
    destination configured later still gets its one alert.
    """
    from .alerting import log_alerts
    from .cases import case_alert

    try:
        pending = workflow.store.cases_awaiting_alert()
    except Exception as exc:
        step.failed += 1
        step.detail.setdefault("errors", []).append({"error": _bounded(exc)})
        return
    for row in pending:
        invoice = workflow.store.get_invoice(row["invoice_id"])
        alert = case_alert(
            row,
            workflow.case_items(row["invoice_id"]),
            invoice.invoice_number if invoice else row["invoice_id"],
        )
        log_alerts([alert])
        alerts.append(alert.to_dict())
        if sink is None:
            continue
        failures = sink.send([alert])
        if failures:
            # Only the error's type, never its message: a transport error names the destination URL,
            # and the case history is not a place for it.
            text = str(failures[0].get("error") or "")
            code = text.split(":", 1)[0].strip()[:MAX_ERROR_CHARS] if ":" in text else "delivery_failed"
            workflow.store.record_case_event(row["invoice_id"], "alert_failed", code or "delivery_failed")
            delivery.append({"code": alert.code, "invoice_id": row["invoice_id"], "error": code or "delivery_failed"})
        else:
            workflow.store.record_case_event(row["invoice_id"], "alert_sent")
            delivery.append({"code": alert.code, "invoice_id": row["invoice_id"]})


def _recheck_cases(
    workflow: APWorkflow,
    remaining: int,
    alerts_sink: Any | None,
    alerts: list[dict[str, Any]],
    delivery: list[dict[str, Any]],
) -> StepReport:
    """Re-read the evidence behind open cases, then alert on the ones nobody has been told about.

    Only a change in the evidence, or a tightened screening policy, causes another evaluation, so a
    pass that finds nothing new writes nothing. Re-evaluating is the same call a person would make; no case can approve,
    waive or pay anything, and a case that clears only leaves the invoice in the eligible state it
    would have reached on its own.
    """
    step = StepReport(name="cases")
    try:
        # These can have no open case to find them by, such as a match accepted before the policy changed. They
        # go first: every open case uses up the pass's actions, changed or not, and these are one-offs.
        to_check = workflow.invoices_to_catch_up()
        # A rejected invoice is not evaluated here, so its case must not take an action from one that is.
        to_check += [
            row["invoice_id"]
            for row in workflow.store.open_case_rows()
            if row["invoice_id"] not in to_check and not workflow.rejected(row["invoice_id"])
        ]
    except Exception as exc:
        step.error = _bounded(exc)
        step.failed += 1
        return step
    for invoice_id in to_check:
        step.examined += 1
        if remaining <= 0:
            step.detail["deferred"] = step.detail.get("deferred", 0) + 1
            continue
        try:
            outcome = workflow.recheck_case(invoice_id)
        except WorkflowError as exc:
            step.failed += 1
            step.detail.setdefault("refusals", {})
            step.detail["refusals"][exc.code] = step.detail["refusals"].get(exc.code, 0) + 1
            continue
        except Exception as exc:
            step.failed += 1
            step.detail.setdefault("errors", [])
            if len(step.detail["errors"]) < 5:
                step.detail["errors"].append({"invoice_id": invoice_id, "error": _bounded(exc)})
            continue
        remaining -= 1
        if not outcome.get("changed"):
            step.skipped += 1
            continue
        step.acted += 1
        step.detail.setdefault("rechecked", [])
        if len(step.detail["rechecked"]) < 5:
            step.detail["rechecked"].append(
                {"invoice_id": invoice_id, "status": outcome.get("status"), "action": outcome.get("action")}
            )
    _deliver_case_alerts(workflow, step, alerts_sink, alerts, delivery)
    return step


def _backoff_remaining(payment: dict, now: datetime) -> int | None:
    """Seconds until this payment's writeback is worth retrying, if it is in backoff.

    A definite failure schedules the next attempt; an uncertain one does not, because the write may
    have committed and finding out is urgent.
    """
    next_attempt = payment.get("erp_next_attempt_at")
    if not next_attempt:
        return None
    from .monitoring import _parse  # one date parser, already written and tested

    due = _parse(str(next_attempt))
    if due is None:
        return None
    remaining = int((due - now).total_seconds())
    return remaining if remaining > 0 else None


def _snapshot(workflow: APWorkflow, report: PassReport) -> dict[str, Any] | None:
    from .metrics import collect

    try:
        return collect(workflow)
    except Exception as exc:  # pragma: no cover - collect reads defensively already
        report.alert_delivery.append({"code": "snapshot_failed", "error": _bounded(exc)})
        return None


def _raise_alerts(workflow: APWorkflow, report: PassReport, snapshot: dict[str, Any] | None, sink: Any | None) -> None:
    """Work out what is worth telling someone, record it on the pass, and send if configured."""
    from .alerting import evaluate_alerts, log_alerts
    from .metrics import marked_unknown_payments

    if snapshot is None:
        return
    # The comparison can have found some since.
    snapshot["unknown_payments"] = marked_unknown_payments(workflow, utcnow())
    # The pass being reported is not recorded yet, so it is added to the streak the store knows.
    streak = snapshot["worker_consecutive_failures"]
    consecutive = 0 if report.outcome == "ok" else streak + 1
    alerts = evaluate_alerts(
        outcome=report.outcome,
        consecutive_failures=consecutive,
        snapshot=snapshot,
        settings=workflow.settings,
    )
    report.alerts = [alert.to_dict() for alert in alerts]
    if not alerts:
        return
    log_alerts(alerts)
    if sink is None:
        return
    report.alert_delivery = sink.send(alerts)


def _needs_reconcile(payment: dict, state: str) -> bool:
    from .domain import WorkflowState

    if state in {WorkflowState.ERP_RECORDED.value} or payment.get("state") == WorkflowState.FAILED.value:
        # A failed payment is final for the worker. Only a person authorizes a new attempt.
        return False
    status = str(payment.get("confirmation_status") or "")
    return status in RESUMABLE_CONFIRMATIONS or status in UNFINISHED_SUBMISSIONS


def _resume_due(workflow: APWorkflow, invoice_id: str, payment: dict) -> bool:
    """An unfinished submission waits out its lease; every other resumable status is due now."""
    if str(payment.get("confirmation_status") or "") not in UNFINISHED_SUBMISSIONS:
        return True
    age = workflow.store.payment_age_seconds(invoice_id)
    return age is not None and age >= workflow.settings.payment_resume_after_seconds


#: A writeback disabled from configuration cannot be retried into working: every attempt writes an
#: event and changes nothing. These are the only disables the worker skips. Everything else that
#: disabled a writeback was a provider condition, and the provider is the thing worth asking again.
#: Treating them alike is how a payment settled on chain stayed unbooked with no path back.
PERMANENT_WRITEBACK_DISABLES = frozenset({"ACCOUNTING_MAPPING_INCOMPLETE"})


def _needs_writeback(payment: dict, state: str) -> bool:
    """Whether the ledger is still missing something for a settled payment.

    The state answers this, not one status field. A writeback has two documents, so the payment entry
    can be recorded while the network-fee entry is not, and a predicate that only reads `erp_status`
    sees "RECORDED" and skips the very invoice that needs finishing.

    A disable is not automatically final either. `NETWORK_FEE_UNAVAILABLE` means the provider could
    not name the fee at that moment, which is a condition that can pass; only a configuration
    problem is skipped outright.
    """
    from .domain import WorkflowState

    if state == WorkflowState.ERP_RECORDED.value:
        return False
    if payment.get("confirmation_status") != "CONFIRMED":
        return False
    if payment.get("erp_status") == "DISABLED" and (
        payment.get("erp_blocked") or payment.get("erp_error_code") in PERMANENT_WRITEBACK_DISABLES
    ):
        # Skipped only while the writeback is still disabled by a connector's blocker, whatever its
        # code; records from before erp_blocked existed are recognised by the built-in's one code.
        # Any later attempt moves erp_status off DISABLED, so a leftover mark or code never keeps a
        # retryable failure out of the worker.
        return False
    return True


def _book_failed_fees(workflow: APWorkflow, step: StepReport, remaining: int) -> int:
    """Book what payments cost that failed on the blockchain. Returns the actions that are left."""
    try:
        failed_payments = workflow.store.unbooked_failed_fees()
    except Exception as exc:
        step.error = _bounded(exc)
        step.failed += 1
        return remaining
    for payment in failed_payments:
        step.examined += 1
        if remaining <= 0:
            step.detail["deferred"] = step.detail.get("deferred", 0) + 1
            continue
        try:
            outcome = workflow.book_failed_fee(payment)
        except Exception as exc:
            outcome = _bounded(exc)
        if outcome in {"DISABLED", "IN_PROGRESS"}:
            step.skipped += 1
            continue
        remaining -= 1
        if outcome == "RECORDED":
            step.acted += 1
        else:
            step.failed += 1
            step.detail["failed_payment_fees"] = step.detail.get("failed_payment_fees", 0) + 1
    return remaining


def _reconcile_payment(workflow: APWorkflow, invoice) -> None:
    """Ask again what happened to a settlement we could not confirm. Idempotent by design."""
    workflow.reconcile_payment(invoice.id)


def _retry_writeback(workflow: APWorkflow, invoice) -> None:
    workflow.retry_erp_writeback(invoice.id)


#: Bills one pass may try without taking them in. Each costs a request to the accounting system, and the same
#: ones are declined again every time.
MAX_NOT_TAKEN_IN_PER_PASS = 50
INTAKE_RESUME_KEY = "intake_resume_after"


def _intake(workflow: APWorkflow, remaining: int) -> StepReport:
    """Bring payables the ledger still owes into the local queue, then evaluate them.

    Discovery decides only what to look at. Everything after it is the same path a person would
    take by hand: the connector imports the payable, and the deterministic policy decides. The
    worker has no approval path, so an invoice that fails a check escalates for a human, and
    payment stays the separate autopay decision.
    """
    step = StepReport(name="intake")
    lister = getattr(workflow.accounting, "list_open_payables", None)
    if lister is None:
        step.skipped += 1
        step.detail["reason"] = "the accounting connector cannot enumerate payables"
        return step
    try:
        external_ids = lister()
    except Exception as exc:
        step.error = _bounded(exc)
        step.failed += 1
        return step

    # What was already here before this pass, so the reconsideration below never counts a payable
    # that this same pass just discovered and evaluated.
    existing = workflow.store.list_invoices()
    known = {invoice.purchase_invoice_id for invoice, _state in existing}
    # Invoices that are here already and came due go first. New bills wait their turn.
    _reconsider(workflow, step, remaining, existing)
    remaining -= step.acted
    new = [str(external_id) for external_id in external_ids if external_id and external_id not in known]
    step.skipped += len(external_ids) - len(new)
    # After a pass that stopped at the limit below, go on behind the last bill it tried. That one may be paid by
    # now, so all of them are kept and the last one still open counts.
    saved = workflow.store.get_deployment_setting(INTAKE_RESUME_KEY)
    position = {external_id: index for index, external_id in enumerate(new)}
    last = next((position[name] for name in reversed(json.loads(saved or "[]")) if name in position), None)
    if last is not None:
        new = new[last + 1 :] + new[: last + 1]
    not_taken: list[str] = []
    for external_id in new:
        if external_id in known:
            step.skipped += 1
            continue
        step.examined += 1
        if remaining <= 0 or len(not_taken) >= MAX_NOT_TAKEN_IN_PER_PASS:
            step.detail["deferred"] = step.detail.get("deferred", 0) + 1
            continue
        try:
            invoice, _is_new = workflow.import_invoice(external_id, intake_key(external_id))
            # The import returns an invoice it already knows, for example one relinked to another payable.
            workflow.evaluate(invoice.id, keep_rejection=True)
            known.add(external_id)
            remaining -= 1
            step.acted += 1
        except WorkflowError as exc:
            # A refusal is an answer, not a fault. The ledger can hold payables this system will not
            # settle: a foreign currency it has no rate for, a duplicate invoice number, a record
            # that vanished between the listing and the read. Declining the same ones every pass is
            # not a failure worth alerting on, so the reason is recorded for the operator instead.
            not_taken.append(external_id)
            step.skipped += 1
            step.detail.setdefault("declined_codes", {})
            step.detail["declined_codes"][exc.code] = step.detail["declined_codes"].get(exc.code, 0) + 1
            step.detail.setdefault("declined", [])
            if len(step.detail["declined"]) < 5:
                step.detail["declined"].append({"external_id": external_id, "code": exc.code, "reason": _reason(exc)})
        except Exception as exc:
            not_taken.append(external_id)
            step.failed += 1
            step.detail.setdefault("errors", [])
            if len(step.detail["errors"]) < 5:
                step.detail["errors"].append({"external_id": external_id, "error": _bounded(exc)})
    if len(not_taken) >= MAX_NOT_TAKEN_IN_PER_PASS:
        workflow.store.set_deployment_setting(INTAKE_RESUME_KEY, json.dumps(not_taken))
    elif saved and not step.detail.get("deferred"):
        # Every bill had its turn. A pass that ran out of actions keeps the place instead.
        workflow.store.set_deployment_setting(INTAKE_RESUME_KEY, None)
    return step


def _reconsider(workflow: APWorkflow, step: StepReport, remaining: int, existing: list) -> None:
    """Re-evaluate payables the queue is holding until their due date.

    Discovery only looks at payables it has never seen, and every other step here repairs work a
    decision already authorized. Nothing looked at a payable parked in WAITING ever again, so an
    invoice that arrived before it was due waited for a person to press evaluate on the day it
    became payable. Payables normally arrive before their due date, so that was the ordinary case
    rather than an edge one.

    Only the timing is reconsidered, and only when the policy's own window says the answer can have
    changed, so an invoice is never paid early. Every other state belongs to somebody else: HELD and
    ESCALATED to a person, the payment states to the reconcile and writeback steps, and the worker
    never overrides a human or a decision.

    The snapshot is the queue as it stood before this pass discovered anything, because a payable
    imported moments ago was just evaluated against this same clock and would only be decided twice.
    """
    from datetime import date

    from .domain import WorkflowState
    from .policy import payment_window

    # The policy decides on `date.today()`, so the trigger that anticipates it has to read the same
    # calendar. `utcnow().date()` is a different day either side of midnight, which would have this
    # re-evaluating an invoice the policy is about to park again.
    today = date.today()
    for invoice, state in existing:
        if state != WorkflowState.WAITING.value:
            continue
        due_soon, discount_due = payment_window(workflow.settings, invoice, today)
        if not (due_soon or discount_due):
            # Genuinely not due yet. Waiting is a decision, not an oversight.
            step.skipped += 1
            continue
        step.examined += 1
        if remaining <= 0:
            step.detail["deferred"] = step.detail.get("deferred", 0) + 1
            continue
        try:
            workflow.evaluate(invoice.id, keep_rejection=True)
            remaining -= 1
            step.acted += 1
            step.detail.setdefault("reconsidered", [])
            if len(step.detail["reconsidered"]) < 5:
                step.detail["reconsidered"].append({"invoice_id": invoice.id, "was": state})
        except WorkflowError as exc:
            step.skipped += 1
            step.detail.setdefault("declined_codes", {})
            step.detail["declined_codes"][exc.code] = step.detail["declined_codes"].get(exc.code, 0) + 1
        except Exception as exc:
            step.failed += 1
            step.detail.setdefault("errors", [])
            if len(step.detail["errors"]) < 5:
                step.detail["errors"].append({"invoice_id": invoice.id, "error": _bounded(exc)})


def _reason(exc: BaseException) -> str:
    """What the workflow said, plus the cause it wrapped, bounded for the record.

    ``import_invoice`` flattens every connector failure into one code, so without the cause an
    operator sees 'accounting_read_failed' and cannot tell a missing FX rate from an outage.
    """
    cause = exc.__cause__
    text = str(exc) if cause is None else f"{exc} Cause: {type(cause).__name__}: {cause}"
    return text[:MAX_ERROR_CHARS]


def _autopay(workflow: APWorkflow, invoices, remaining: int) -> StepReport:
    """Execute recorded advice one payment at a time, rebuilding after every treasury change.

    Planning cannot promote held/unreviewed invoices. Evaluation and submit_payment remain the
    authority, and a pending authorization stops new spending until reconciliation knows its cost.
    Plans are never resumed on restart: even a valid old plan is only historical advice.
    """
    from .deliberation import build_order_planner
    from .prioritisation import PaymentPrioritiser, plan_digest

    step = StepReport(name="autopay")
    omitted: set[str] = set()
    prioritiser = PaymentPrioritiser(
        workflow, planner=build_order_planner(workflow.settings), worker_only=True, omitted=omitted
    )
    # A continually changing ERP or treasury must not spin a worker forever. Successful actions
    # can each require a new plan; allow only three additional invalidations in the same pass.
    for _ in range(max(0, remaining) + 3):
        plan_id = None
        active_invoice_id = None
        try:
            if workflow.store.payments_stop() is not None:
                step.detail["stopped_reason"] = "payments_stopped"
                break
            paused = getattr(workflow.payment_provider, "contract_paused", None)
            if paused and paused():
                step.detail["stopped_reason"] = "guard_paused"
                break
            unresolved = [
                invoice.id
                for invoice, _state in workflow.store.list_invoices()
                if (payment := workflow.store.get_payment(invoice.id)) is not None
                and payment.get("state") != "FAILED"
                and payment.get("confirmation_status") not in {"CONFIRMED", "FAILED"}
            ]
            if unresolved:
                step.detail["stopped_reason"] = "pending_settlement"
                step.detail["pending_invoices"] = unresolved
                break
            plan = prioritiser.plan()
            plan_id = workflow.store.record_payment_plan(plan.to_dict(), plan_digest(plan))
            summary = {"id": plan_id, "ordered_by": plan.ordered_by, "input_digest": plan.input_digest}
            step.detail.setdefault("plans", []).append(summary)

            # Called only within this iteration, so the loop variables are the current plan's.
            def finish(status: str, **outcome) -> None:
                workflow.store.finish_payment_plan(plan_id, status, outcome)  # noqa: B023
                summary.update(status=status, **outcome)  # noqa: B023

            # Persist a changed blocking decision as well as the advice. Reserve allocation
            # exclusions are not review decisions; those remain eligible for a funded later pass.
            blocked = next(
                (entry for entry in plan.excluded if entry.decision_action != DecisionAction.PAY_NOW.value), None
            )
            if blocked and remaining > 0:
                remaining -= 1
                active_invoice_id = blocked.invoice_id
                workflow.evaluate(blocked.invoice_id, keep_rejection=True)
                omitted.add(blocked.invoice_id)
                step.detail.setdefault("reevaluated", []).append(blocked.invoice_id)
                finish("invalidated", reason="candidate_no_longer_payable", invoice_id=blocked.invoice_id)
                continue
            if not plan.ordered:
                finish("empty", reason="no_payable_candidates")
                step.skipped += len(plan.excluded)
                break
            if remaining <= 0:
                step.detail["deferred"] = len(plan.ordered)
                finish("deferred", reason="action_budget_exhausted")
                break
            if plan.input_digest != prioritiser.current_input_digest():
                finish("invalidated", reason="planning_inputs_changed")
                continue

            selected = plan.ordered[0]
            active_invoice_id = selected.invoice_id
            step.examined += 1
            # Re-evaluate using the normal agent/policy and evidence-bound human approval. In
            # particular the previous invoice's settlement changed the next invoice's evidence.
            workflow.evaluate(selected.invoice_id, keep_rejection=True)
            fresh = workflow.store.get_decision(selected.invoice_id) or {}
            if (
                fresh.get("action") != DecisionAction.PAY_NOW.value
                or fresh.get("evidence_hash") != selected.evidence_hash
                or plan.input_digest != prioritiser.current_input_digest()
            ):
                finish("invalidated", reason="prepayment_evidence_changed", invoice_id=selected.invoice_id)
                continue
            remaining -= 1  # A refused/failed authorization attempt also consumes the action cap.
            workflow.submit_payment(selected.invoice_id, authorized_by={"kind": "worker_autopay"})
            step.acted += 1
            payment = workflow.store.get_payment(selected.invoice_id) or {}
            finish(
                "executed",
                invoice_id=selected.invoice_id,
                payment_id=payment.get("payment_id"),
                confirmation_status=payment.get("confirmation_status"),
                erp_status=payment.get("erp_status"),
                reason="replan_before_next_payment",
            )
        except WorkflowError as exc:
            # The next round sees a stop and ends the step. A limit of the contract is no fault of this run.
            waits = {"payments_stopped", *(code for code, _reason in CONTRACT_REFUSALS.values())}
            step.failed += exc.code not in waits
            step.detail.setdefault("refusals", {})[exc.code] = step.detail.get("refusals", {}).get(exc.code, 0) + 1
            if plan_id:
                # Recording failure is itself fail-closed; do not execute another plan without
                # a durable account of what happened to this one.
                try:
                    finish("invalidated", reason=exc.code, invoice_id=active_invoice_id)
                except Exception as record_exc:
                    step.error = _bounded(record_exc)
                    break
            if active_invoice_id:
                omitted.add(active_invoice_id)
            else:
                break
        except Exception as exc:
            step.failed += 1
            step.error = _bounded(exc)
            if plan_id:
                try:
                    finish("failed", reason="execution_or_recording_failed", error=_bounded(exc))
                except Exception:
                    pass
            # The provider may have broadcast before raising, or durability may be lost. Stop
            # instead of funding a second obligation on an uncertain balance.
            break
    else:
        step.detail["stopped_reason"] = "replan_limit_reached"
        step.failed += 1
    return step


def _rescreen(workflow: APWorkflow) -> StepReport:
    """Re-screen counterparties that are past their cadence. The cadence lives in monitoring."""
    step = StepReport(name="rescreen")
    try:
        from .monitoring import rescreen_suppliers

        outcomes = rescreen_suppliers(workflow, source="worker")
        step.examined = len(outcomes)
        for outcome in outcomes:
            detail = outcome.to_dict()
            if detail.get("rechecked"):
                step.acted += 1
            else:
                step.skipped += 1
    except Exception as exc:
        step.error = _bounded(exc)
        step.failed += 1
    return step


def _observe(workflow: APWorkflow) -> StepReport:
    """Report what the money looks like. Observation is not evidence, so this writes nothing.

    The audit chain belongs to decisions. A balance reading is not one, and putting it there would
    make the chain noisy and the metrics depend on a write.
    """
    step = StepReport(name="observe")
    try:
        balance_units = workflow.payment_provider.get_balance().balance_units
    except Exception as exc:
        step.error = _bounded(exc)
        step.failed += 1
        return step
    reserve_units = workflow.settings.min_reserve_units
    step.detail = {
        "treasury_usdc": round(balance_units / 1_000_000, 6),
        "reserve_usdc": float(workflow.settings.min_reserve_usdc),
        "headroom_usdc": round((balance_units - reserve_units) / 1_000_000, 6),
    }
    if balance_units < reserve_units:
        step.detail["warning"] = "the treasury is below the reserve floor"
    if hasattr(workflow.payment_provider, "guard_limits"):
        limits = workflow.payment_provider.guard_limits()
        if limits:
            step.detail["guard"] = {
                key: round(value / 1_000_000, 6) if key.endswith("_cap") else value for key, value in limits.items()
            }
    return step


def _compare(workflow: APWorkflow) -> StepReport | None:
    """Read the contract's payments on and count the ones this app has no record of.

    Last, because a slow node must not hold up a payment.
    """
    from .reconcile import LOG_CHUNK_BLOCKS, read_history, unknown_payments

    step = StepReport(name="compare")
    try:
        # A few queries per pass, because the pages and the payments ask the same node.
        history = read_history(workflow.store, workflow.settings, max_blocks=5 * LOG_CHUNK_BLOCKS)
        if history is None:
            return None
        step.detail = {"compared_through": history["through_time"], "caught_up": bool(history["caught_up"])}
        step.detail["unknown_payments"] = len(unknown_payments(workflow.store, workflow.settings))
    except Exception as exc:
        step.error = _bounded(exc)
        step.failed += 1
    return step


def _record(workflow: APWorkflow, report: PassReport) -> None:
    """Persist the pass so the API process can report on a worker it cannot see."""
    try:
        workflow.store.record_worker_run(
            report.started_at.isoformat(), report.finished_at.isoformat(), report.outcome, report.to_dict()
        )
    except Exception as exc:  # pragma: no cover - defensive: a pass already did its work
        print(f"worker: could not record the pass: {_bounded(exc)}", file=sys.stderr)


def run_forever(
    workflow: APWorkflow,
    *,
    interval_seconds: float,
    autopay: bool = False,
    intake: bool = False,
    rescreen: bool = True,
    max_actions: int = 25,
    stop_event: threading.Event | None = None,
    sleep: Callable[[float], bool] | None = None,
    on_pass: Callable[[PassReport], None] | None = None,
) -> None:
    """Run passes until interrupted. A failing pass is reported and the loop continues.

    `sleep` and `on_pass` are injectable so the loop can be tested without waiting and without
    capturing stdout.
    """

    stop = stop_event or threading.Event()
    waiter = sleep or (lambda seconds: stop.wait(seconds))
    sink = _build_sink(workflow)
    while not stop.is_set():
        try:
            report = run_pass(
                workflow, autopay=autopay, intake=intake, rescreen=rescreen, max_actions=max_actions, alerts_sink=sink
            )
        except Exception as exc:  # pragma: no cover - a pass catches its own step failures
            print(f"worker: pass aborted: {_bounded(exc)}", file=sys.stderr)
        else:
            print(report.summary_line(), flush=True)
            if on_pass is not None:
                on_pass(report)
        if waiter(interval_seconds):
            break


def _build_sink(workflow: APWorkflow) -> Any | None:
    """The configured destination, or nothing. An unconfigured loop still records its alerts."""
    url = getattr(workflow.settings, "alert_webhook_url", None)
    if not url:
        return None
    from .alerting import WebhookSink

    return WebhookSink(url, min_interval_seconds=workflow.settings.alert_min_interval_seconds)


def _cli_or_setting(cli_value: bool | None, configured_value: bool) -> bool:
    """Let an explicit CLI choice override configuration, otherwise use the configured default."""
    return configured_value if cli_value is None else cli_value


def _build_parser():
    import argparse

    parser = argparse.ArgumentParser(description="Run the arc-payables background worker.")
    parser.add_argument(
        "--once", action="store_true", help="Run a single pass and exit; exit 1 if it did not finish cleanly"
    )
    parser.add_argument(
        "--interval", type=float, default=None, help="Seconds between passes (default: WORKER_INTERVAL_SECONDS)"
    )
    parser.add_argument(
        "--autopay",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Pay invoices the policy already authorized (overrides WORKER_AUTOPAY)",
    )
    parser.add_argument(
        "--intake",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Import and evaluate payables the ledger still owes (overrides WORKER_INTAKE)",
    )
    parser.add_argument("--no-rescreen", action="store_true", help="Skip re-screening in this process")
    parser.add_argument(
        "--max-actions", type=int, default=None, help="Cap actions per pass (default: WORKER_MAX_ACTIONS_PER_PASS)"
    )
    return parser


def main() -> None:
    from .runtime import build_workflow
    from .settings import get_settings

    args = _build_parser().parse_args()
    settings = get_settings()
    # One process, one workflow: the same wiring the API uses, without importing the HTTP app.
    workflow = build_workflow(settings)
    autopay = _cli_or_setting(args.autopay, settings.worker_autopay)
    intake = _cli_or_setting(args.intake, settings.worker_intake)

    if args.once:
        report = run_pass(
            workflow,
            autopay=autopay,
            intake=intake,
            rescreen=not args.no_rescreen,
            max_actions=args.max_actions if args.max_actions is not None else settings.worker_max_actions_per_pass,
            alerts_sink=_build_sink(workflow),
        )
        print(report.summary_line())
        raise SystemExit(0 if report.outcome == "ok" else 1)

    stop = threading.Event()

    def handle_signal(signum, _frame):  # pragma: no cover - signal handling
        print(f"worker: signal {signum}, finishing the current pass", flush=True)
        stop.set()

    for name in ("SIGINT", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), handle_signal)

    if autopay and settings.network.name == "mainnet" and not settings.worker_mainnet_autopay:
        print(
            "worker: autopay is on but Arc mainnet also needs WORKER_MAINNET_AUTOPAY=true; no payment will be made",
            file=sys.stderr,
            flush=True,
        )
    interval = args.interval or settings.worker_interval_seconds
    print(
        f"worker: every {interval:g}s, autopay={'on' if autopay else 'off'}, intake={'on' if intake else 'off'}",
        flush=True,
    )
    run_forever(
        workflow,
        interval_seconds=interval,
        autopay=autopay,
        intake=intake,
        rescreen=not args.no_rescreen,
        max_actions=args.max_actions if args.max_actions is not None else settings.worker_max_actions_per_pass,
        stop_event=stop,
    )
