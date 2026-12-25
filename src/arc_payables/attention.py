"""What needs a person, in one place.

The system records states, alerts and audit entries in several places, and an operator should not have
to know where to look. This collects the work that is waiting on a human, and the alerts a webhook
would have sent, into one answer.

It reads the same snapshot the metrics are rendered from, so a screen driven by this cannot disagree
with a scraper. It is read-only. Nothing here resolves anything: acting on an item still goes through
the same approval or reconciliation path a person would use by hand.
"""

from __future__ import annotations

from typing import Any

from .alerting import gas_is_low
from .domain import WorkflowState, is_simulated, shown_amounts, units_to_usdc
from .service import BOOKING_MISMATCHES, UNDECIDED_BY_A_PERSON, fee_stays_unknown

CRITICAL = "critical"
WARNING = "warning"
INFO = "info"

MAX_ITEMS = 25
"""One screen, not a dump. The count is always reported even when the list is capped."""

#: States that are waiting on a person rather than on the machine.
HUMAN_STATES: dict[str, tuple[str, str]] = {
    WorkflowState.ESCALATED.value: (WARNING, "to review"),
    WorkflowState.HELD.value: (WARNING, "on hold"),
    WorkflowState.NEEDS_RECONCILIATION.value: (CRITICAL, "with an unclear result"),
    WorkflowState.FAILED.value: (WARNING, "with a failed payment"),
}


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _item(code: str, severity: str, summary: str, count: int, **detail: Any) -> dict[str, Any]:
    return {"code": code, "severity": severity, "summary": summary, "count": count, "detail": detail}


def build_attention(workflow: Any) -> dict[str, Any]:
    """Everything waiting on a person, plus the alerts the last pass raised."""
    from .metrics import collect

    snapshot = collect(workflow)
    store = workflow.store
    items: list[dict[str, Any]] = []

    by_state: dict[str, list[dict[str, Any]]] = {}
    waiting_units: dict[str, int] = {}
    without_rate: dict[str, int] = {}
    # Stored as payable or not due yet, but its accepted sanctions match no longer counts. get_invoice says so too.
    withdrawn = set(workflow.invoices_behind_screening_policy())
    for invoice, state in store.list_invoices():
        if state in UNDECIDED_BY_A_PERSON and invoice.id in withdrawn:
            state = WorkflowState.ESCALATED.value
        if state not in HUMAN_STATES:
            # Evaluating a failed invoice again moves it to a decision state such as ELIGIBLE, but its
            # payment is still failed and only a person can authorize a new attempt.
            payment = store.get_payment(invoice.id)
            if not payment or payment.get("state") != WorkflowState.FAILED.value:
                continue
            state = WorkflowState.FAILED.value
        owed = workflow.owed_usdc(invoice)
        waiting_units[state] = waiting_units.get(state, 0) + (owed or 0)
        without_rate[state] = without_rate.get(state, 0) + (owed is None)
        by_state.setdefault(state, []).append(
            {
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "supplier_id": invoice.supplier_id,
                **shown_amounts(invoice, owed),
                "due_date": invoice.due_date.isoformat(),
            }
        )

    for state, (severity, why) in HUMAN_STATES.items():
        waiting = by_state.get(state, [])
        if not waiting:
            continue
        count = len(waiting)
        noun = "invoice" if count == 1 else "invoices"
        items.append(
            _item(
                f"invoice_{state.lower()}",
                severity,
                f"{count} {noun} {why}",
                count,
                invoices=waiting[:MAX_ITEMS],
                total_usdc=units_to_usdc(waiting_units[state]),
                # Invoices in a currency without an exchange rate, which the total leaves out.
                not_counted=without_rate[state],
            )
        )

    # Money that moved or may have moved, and the ledger's view of it.
    uncertain: list[dict[str, Any]] = []
    unrecorded: list[dict[str, Any]] = []
    by_hand: list[dict[str, Any]] = []
    for invoice, _state in store.list_invoices():
        payment = store.get_payment(invoice.id)
        if not payment:
            continue
        record = {
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "transaction_hash": payment.get("transaction_hash"),
            "simulated": is_simulated(payment),
            "erp_status": payment.get("erp_status"),
            "erp_attempts": payment.get("erp_attempts"),
            "erp_next_attempt_at": payment.get("erp_next_attempt_at"),
            "erp_error_code": payment.get("erp_error_code") or payment.get("erp_fee_error_code"),
        }
        if str(payment.get("confirmation_status") or "") in {"UNCERTAIN", "PENDING"}:
            uncertain.append(record)
        not_booked = str(payment.get("erp_status") or "") in {"PENDING", "UNKNOWN"}
        if (payment.get("confirmation_status") == "CONFIRMED" and not_booked) or fee_stays_unknown(payment):
            unrecorded.append(record)
        if payment.get("erp_status") == "DISABLED" and payment.get("erp_error_code") in BOOKING_MISMATCHES:
            by_hand.append(record)

    if uncertain:
        items.append(
            _item(
                "settlements_unconfirmed",
                CRITICAL,
                f"{_count(len(uncertain), 'payment')} without a confirmation. Do not send again.",
                len(uncertain),
                payments=uncertain[:MAX_ITEMS],
            )
        )
    if unrecorded:
        items.append(
            _item(
                "payments_not_in_ledger",
                CRITICAL,
                f"{_count(len(unrecorded), 'payment')} not in the accounting system yet.",
                len(unrecorded),
                payments=unrecorded[:MAX_ITEMS],
            )
        )
    if by_hand:
        items.append(
            _item(
                "payments_to_book_by_hand",
                CRITICAL,
                f"{_count(len(by_hand), 'payment')} to book by hand, because the invoice has another bill or amount now.",
                len(by_hand),
                payments=by_hand[:MAX_ITEMS],
            )
        )
    if snapshot["audit_chain_ok"] == 0:
        items.append(
            _item(
                "audit_chain_broken",
                CRITICAL,
                "The history did not pass its check.",
                1,
                entries=snapshot["audit_entries"],
            )
        )
    headroom = snapshot["reserve_headroom_usdc"]
    if headroom is not None and headroom < 0:
        items.append(
            _item(
                "reserve_breached",
                CRITICAL,
                f"The balance is {abs(headroom):.6f} USDC below the reserve.",
                1,
                headroom_usdc=headroom,
                reserve_usdc=snapshot["reserve_usdc"],
            )
        )
    if snapshot["contract_problem"]:
        # What is wrong. The steps out of it are in the explanation of this code.
        reason = snapshot["contract_problem"].split(". ")[0]
        items.append(_item("wrong_contract", CRITICAL, f"Nothing can be paid: {reason}.", 1))
    elif not snapshot["treasury_available"]:
        items.append(_item("treasury_unreadable", WARNING, "The balance could not be read.", 1))
    if snapshot["payments_stop"]:
        items.append(_item("payments_stopped", WARNING, "All payments are stopped.", 1))
    if gas_is_low(snapshot):
        text = f"The paying wallet has {snapshot['wallet_gas_usdc']:.6f} USDC left for gas."
        if snapshot["wallet_gas_sponsored"]:
            text += " That is fine as long as Circle pays the gas."
        items.append(_item("wallet_gas_low", INFO if snapshot["wallet_gas_sponsored"] else WARNING, text, 1))
    if snapshot["backup"]["overdue"]:
        newest = snapshot["backup"]["newest_at"]
        text = "The newest backup is too old." if newest else "There is no backup."
        items.append(_item("backup_overdue", CRITICAL, text, 1))
    if snapshot["unknown_payments"]:
        count = len(snapshot["unknown_payments"])
        new = any(entry["new"] for entry in snapshot["unknown_payments"])
        items.append(
            _item(
                "unknown_payments",
                CRITICAL if new else WARNING,
                f"{_count(count, 'payment')} on the blockchain that this app doesn't know.",
                count,
            )
        )
    if snapshot["guard_paused"]:
        items.append(_item("guard_paused", WARNING, "The payment contract is paused.", 1))
    if snapshot["screenings_due"]:
        count = snapshot["screenings_due"]
        items.append(
            _item(
                "screenings_due",
                WARNING,
                f"{_count(count, 'supplier')} with open invoices need a new sanctions check.",
                count,
            )
        )
    if snapshot["worker_consecutive_failures"]:
        items.append(
            _item(
                "worker_failing",
                WARNING if snapshot["worker_consecutive_failures"] < 3 else CRITICAL,
                f"{_count(snapshot['worker_consecutive_failures'], 'automatic run')} in a row had problems.",
                snapshot["worker_consecutive_failures"],
                last_outcome=snapshot["worker_last_outcome"],
            )
        )
    if snapshot["worker_last_run_timestamp"] is None:
        items.append(
            _item(
                "worker_never_ran",
                INFO,
                "The automatic run has never started.",
                1,
            )
        )

    worker = store.worker_summary()
    alerts = ((worker.get("last") or {}).get("detail") or {}).get("alerts", [])

    order = {CRITICAL: 0, WARNING: 1, INFO: 2}
    items.sort(key=lambda item: (order.get(item["severity"], 3), item["code"]))
    return {
        "ok": not any(item["severity"] == CRITICAL for item in items),
        "critical": sum(1 for item in items if item["severity"] == CRITICAL),
        "warning": sum(1 for item in items if item["severity"] == WARNING),
        "items": items,
        "alerts": alerts,
        "treasury_usdc": snapshot["treasury_usdc"] if snapshot["treasury_available"] else None,
        "audit_entries": snapshot["audit_entries"],
    }
