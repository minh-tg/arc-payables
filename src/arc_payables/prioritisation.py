"""Which payable to pay first, when the treasury cannot cover them all.

Individual evaluation answers "may this invoice be paid?". It cannot answer the question a
treasury actually faces: several invoices are payable, the balance covers some of them, and
paying the wrong one first costs money or breaks a promise. This module answers that second
question without creating a new way to authorize anything.

The split is deliberate and load-bearing:

* **Ordering is advisory.** It ranks candidates and explains itself. Every ranked payment must
  still pass the same per-invoice evaluation, policy, permit and on-chain guard.
* **Spending is deterministic.** The allocation applies the reserve floor and the balance in
  code, by walking the order and stopping when the next invoice would breach the reserve. A
  deliberating layer may reorder the queue; it never decides how much money leaves.

So the worst a confused or compromised planner can do is sequence the same payments
differently. It cannot add an invoice, drop the floor, or spend a cent more.

Building a plan is read-only: it derives decisions from live evidence without recording them,
so asking "what should we pay next?" never mutates workflow state.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from .agent import EvidenceDecisionAgent
from .contract_reads import PAUSED
from .domain import USDC_SCALE, DecisionAction, InvoiceRecord, WorkflowState, shown_amounts, units_to_usdc
from .policy import read_recorded_invoices
from .service import CONTRACT_REFUSALS, WorkflowError, invoice_fingerprint

#: Codes recorded for invoices that are visible in a plan but not payable.
EXCLUDED_NOT_ELIGIBLE = "not_payable_now"
EXCLUDED_BELOW_RESERVE = "would_breach_the_reserve_floor"
EXCLUDED_EVIDENCE_UNAVAILABLE = "evidence_unavailable"
EXCLUDED_RETRY_REQUIRES_PERSON = "retry_requires_person"
EXCLUDED_REJECTED = "rejected_by_reviewer"

DISCOUNT_RANK_WINDOW_DAYS = 3
DUE_IMMINENT_DAYS = 1


def rank_key(invoice: InvoiceRecord, today: date, amount_units: int) -> tuple:
    """The fast, explainable ordering. Highest sorts first.

    A tuple of business facts rather than weighted magic numbers, so a reviewer can read the
    reason for a position straight off the invoice: an expiring discount beats a late invoice,
    lateness beats imminentness, and between equals the smaller obligation goes first, because
    it clears more of the queue per unit of cash.
    """
    discount = 1 if _discount_expiring(invoice, today) else 0
    overdue = 1 if invoice.due_date < today else 0
    due_soon = 1 if invoice.due_date <= today + timedelta(days=DUE_IMMINENT_DAYS) else 0
    return (discount, overdue, due_soon, -amount_units, invoice.due_date.isoformat(), invoice.invoice_number)


def rank_reasons(invoice: InvoiceRecord, today: date) -> list[str]:
    """Named reasons for a position, ordered by the sort key they correspond to."""
    reasons: list[str] = []
    if _discount_expiring(invoice, today):
        reasons.append("early_payment_discount_expiring")
    if invoice.due_date < today:
        reasons.append("already_overdue")
    elif invoice.due_date <= today + timedelta(days=DUE_IMMINENT_DAYS):
        reasons.append("due_immediately")
    if invoice.discount_percent:
        reasons.append(f"discount_{invoice.discount_percent}_percent_available")
    return reasons or ["no_urgency_signal"]


def _discount_expiring(invoice: InvoiceRecord, today: date) -> bool:
    return bool(
        invoice.discount_percent
        and invoice.discount_deadline
        and today <= invoice.discount_deadline <= today + timedelta(days=DISCOUNT_RANK_WINDOW_DAYS)
    )


@dataclass(frozen=True)
class PlanEntry:
    invoice_id: str
    invoice_number: str
    supplier_id: str
    amount: str
    currency: str
    amount_usdc: str | None
    action: str
    reason: str
    reasons: tuple[str, ...] = ()
    projected_balance_usdc: str | None = None
    decision_action: str | None = None
    evidence_hash: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "invoice_id": self.invoice_id,
            "invoice_number": self.invoice_number,
            "supplier_id": self.supplier_id,
            "amount": self.amount,
            "currency": self.currency,
            "amount_usdc": self.amount_usdc,
            "action": self.action,
            "reason": self.reason,
            "reasons": list(self.reasons),
            "projected_balance_usdc": self.projected_balance_usdc,
            "decision_action": self.decision_action,
            "evidence_hash": self.evidence_hash,
        }


@dataclass(frozen=True)
class PaymentPlan:
    ordered: tuple[PlanEntry, ...]
    excluded: tuple[PlanEntry, ...]
    balance_usdc: str
    reserve_floor_usdc: str
    spendable_usdc: str
    planned_spend_usdc: str
    ordered_by: str
    rationale: str
    deliberations: tuple[dict, ...] = field(default_factory=tuple)
    input_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ordered": [entry.to_dict() for entry in self.ordered],
            "excluded": [entry.to_dict() for entry in self.excluded],
            "balance_usdc": self.balance_usdc,
            "reserve_floor_usdc": self.reserve_floor_usdc,
            "spendable_usdc": self.spendable_usdc,
            "planned_spend_usdc": self.planned_spend_usdc,
            "ordered_by": self.ordered_by,
            "rationale": self.rationale,
            "deliberations": [dict(item) for item in self.deliberations],
            "input_digest": self.input_digest,
        }


def allocate(
    ranked: list[dict], balance_units: int, reserve_units: int
) -> tuple[list[PlanEntry], list[PlanEntry], int]:
    """Walk an order and spend in code, stopping at the reserve floor.

    Deterministic on purpose: the ordering may come from a model, what is affordable never
    does. An invoice the balance cannot cover is reported with its reason rather than silently
    dropped, so the whole queue stays visible in the plan.
    """
    ordered: list[PlanEntry] = []
    excluded: list[PlanEntry] = []
    remaining = balance_units
    spent = 0
    for candidate in ranked:
        invoice: InvoiceRecord = candidate["invoice"]
        amount: int = candidate["amount_units"]
        entry: dict[str, Any] = {
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "supplier_id": invoice.supplier_id,
            **shown_amounts(invoice, amount),
            "reasons": tuple(candidate["reasons"]),
            "decision_action": candidate["decision_action"],
            "evidence_hash": candidate.get("evidence_hash"),
        }
        if remaining - amount < reserve_units:
            # The reserve code is added to the entry's own reasons rather than replacing them,
            # so the plan still shows why the invoice was a candidate in the first place.
            unaffordable = {**entry, "reasons": tuple(entry["reasons"]) + (EXCLUDED_BELOW_RESERVE,)}
            excluded.append(
                PlanEntry(
                    **unaffordable,
                    action=DecisionAction.WAIT.value,
                    reason=(f"Paying this now would use part of the {units_to_usdc(reserve_units)} USDC reserve."),
                    projected_balance_usdc=None,
                )
            )
            continue
        remaining -= amount
        spent += amount
        ordered.append(
            PlanEntry(
                **entry,
                action=DecisionAction.PAY_NOW.value,
                reason=candidate["reason"],
                projected_balance_usdc=units_to_usdc(remaining),
            )
        )
    return ordered, excluded, spent


class PaymentPrioritiser:
    """Builds a plan from live evidence. Read-only: it records and authorizes nothing."""

    name = "heuristics"

    def __init__(self, workflow, planner=None, *, worker_only: bool = False, omitted: set[str] | None = None):
        self.workflow = workflow
        self.planner = planner
        self.worker_only = worker_only
        self.omitted = omitted if omitted is not None else set()
        # Ordering always starts from the fast, explainable layer, even when a planner is
        # configured, so there is a trustworthy order to fall back to.
        self.fast = EvidenceDecisionAgent()

    def candidates(self, approvals: dict[str, dict] | None = None) -> list[dict]:
        """Every invoice with a live, read-only decision, ranked by the fast layer."""
        today = date.today()
        approvals = approvals or {}
        eligible: list[dict] = []
        blocked: list[dict] = []
        # Read once and shared by every invoice below. Reading it per invoice made the plan's cost
        # grow with the square of the ledger. The plan is advice: paying evaluates again, from a
        # fresh read.
        recorded = read_recorded_invoices(self.workflow.store, self.workflow.policy.converter)
        contract_seen: dict[str, Any] = {}
        for invoice, state in self.workflow.store.list_invoices():
            # Advice cannot rank an already-authorized payment as a new obligation. The worker
            # also cannot promote a received, held or human-escalated invoice by planning it.
            if invoice.id in self.omitted:
                continue
            payment = self.workflow.store.get_payment(invoice.id)
            if payment is not None:
                # A failed payment leaves the invoice owed, so the plan and the forecast still show it,
                # as an obligation only a person can pay again. The worker never plans a retry.
                if payment.get("state") == WorkflowState.FAILED.value and not self.worker_only:
                    blocked.append(
                        _blocked(
                            invoice,
                            EXCLUDED_RETRY_REQUIRES_PERSON,
                            "The last payment failed. Run the checks and pay it again by hand.",
                        )
                    )
                continue
            if self.worker_only:
                prior = self.workflow.store.get_decision(invoice.id) or {}
                if state != WorkflowState.ELIGIBLE.value or prior.get("action") != DecisionAction.PAY_NOW.value:
                    continue
            if invoice.id not in approvals and self.workflow.rejected(invoice.id):
                # Whatever the evidence says now, nothing pays it until a person takes the rejection back.
                if not self.worker_only:
                    blocked.append(
                        _blocked(
                            invoice,
                            EXCLUDED_REJECTED,
                            "A reviewer rejected this invoice and has to reopen it first.",
                        )
                    )
                continue
            try:
                context = self.workflow._load_context(invoice)
            except WorkflowError as exc:
                blocked.append(_blocked(invoice, EXCLUDED_EVIDENCE_UNAVAILABLE, str(exc)))
                continue
            except Exception:
                # One connector row can be unavailable without invalidating independent
                # evidence for the other obligations. Never fill the missing facts with advice.
                blocked.append(
                    _blocked(
                        invoice,
                        EXCLUDED_EVIDENCE_UNAVAILABLE,
                        "The accounting data or the balance could not be read.",
                    )
                )
                continue
            recommendation = self.fast.recommend(self.workflow._agent_context(invoice, context))
            approval = (
                approvals.get(invoice.id) if invoice.id in approvals else self.workflow._active_approval(invoice.id)
            )
            decision = self.workflow._decide(invoice, context, recommendation, approval, recorded)
            if decision.action != DecisionAction.PAY_NOW:
                blocked.append(
                    {
                        **_blocked(invoice, decision.action.value, decision.reason, decision.action.value),
                        "evidence_hash": decision.evidence_hash,
                    }
                )
                continue
            amount = self.workflow.owed_usdc(invoice)
            if amount is None:  # The policy holds such an invoice before this.
                blocked.append(_blocked(invoice, EXCLUDED_EVIDENCE_UNAVAILABLE, "No exchange rate is set."))
                continue
            refusal = self._contract_refusal(invoice, context, contract_seen)
            if refusal:
                # Still an approved payment, so it is not evaluated again. It must not take a place in the pay order,
                # because the bills behind it can be paid.
                code, reason = CONTRACT_REFUSALS[refusal]
                blocked.append(
                    {
                        **_blocked(invoice, code, reason, decision.action.value),
                        "evidence_hash": decision.evidence_hash,
                    }
                )
                continue
            eligible.append(
                {
                    "invoice": invoice,
                    "amount_units": amount,
                    "evidence_hash": decision.evidence_hash,
                    "decision_action": decision.action.value,
                    "reasons": (
                        ["critical_supplier"]
                        if invoice.supplier_id in self.workflow.settings.critical_supplier_ids
                        else []
                    )
                    + rank_reasons(invoice, today),
                    "reason": "Can be paid now.",
                    "eligible": True,
                    "sort_key": (
                        invoice.supplier_id in self.workflow.settings.critical_supplier_ids,
                        *rank_key(invoice, today, amount),
                    ),
                }
            )
        eligible.sort(key=lambda item: item["sort_key"], reverse=True)
        return eligible + blocked

    def _contract_refusal(self, invoice: InvoiceRecord, context: dict, seen: dict[str, Any]) -> str | None:
        """The contract's limit that keeps this bill from being paid now. A pause stops all of them and is shown once."""
        supplier = context["accounting"].supplier
        amount = self.workflow.owed_usdc(invoice)
        if not supplier or not supplier.approved_wallet or amount is None:
            return None
        refusal = self.workflow.contract_refusal(supplier.approved_wallet, amount, seen)
        return None if refusal == PAUSED else refusal

    def plan(self, approvals: dict[str, dict] | None = None) -> PaymentPlan:
        balance = self.workflow.payment_provider.get_balance()
        reserve_units = self.workflow.settings.min_reserve_units
        ranked = self.candidates(approvals)
        payable = [item for item in ranked if item["eligible"]]
        blocked = [item for item in ranked if not item["eligible"]]

        inputs = self._input_digest(ranked, balance.balance_units, approvals)
        order, deliberations = self._order(payable, balance.balance_units, reserve_units)
        ordered, unaffordable, spent = allocate(order, balance.balance_units, reserve_units)

        excluded = [
            PlanEntry(
                invoice_id=item["invoice"].id,
                invoice_number=item["invoice"].invoice_number,
                supplier_id=item["invoice"].supplier_id,
                **shown_amounts(item["invoice"], self.workflow.owed_usdc(item["invoice"])),
                action=DecisionAction.HOLD.value,
                reason=item["reason"],
                reasons=(item["code"], item["detail_code"]),
                decision_action=item["decision_action"],
                evidence_hash=item.get("evidence_hash"),
            )
            for item in blocked
        ] + unaffordable

        return PaymentPlan(
            ordered=tuple(ordered),
            excluded=tuple(excluded),
            balance_usdc=units_to_usdc(balance.balance_units),
            reserve_floor_usdc=units_to_usdc(reserve_units),
            spendable_usdc=units_to_usdc(max(0, balance.balance_units - reserve_units)),
            planned_spend_usdc=units_to_usdc(spent),
            ordered_by="planner" if deliberations and deliberations[0].get("outcome") == "used" else self.name,
            rationale=(
                (
                    "Order suggested by the language model. "
                    if deliberations and deliberations[0].get("outcome") == "used"
                    else ""
                )
                + "Critical suppliers come first, then expiring discounts, overdue invoices, invoices due soon, and smaller "
                "amounts. The reserve is left alone."
            ),
            deliberations=tuple(deliberations),
            input_digest=inputs,
        )

    def current_input_digest(self) -> str:
        """Read policy inputs again without invoking a model or recording decisions."""
        balance = self.workflow.payment_provider.get_balance()
        return self._input_digest(self.candidates(), balance.balance_units, None)

    def _input_digest(self, ranked: list[dict], balance_units: int, approvals: dict | None) -> str:
        # Evidence hashes intentionally omit capture timestamps; a new observation of unchanged
        # evidence must not cause an endless replan loop. Include all competing candidates, not
        # just the next invoice, so a changed alternative invalidates the business choice too.
        payload = {
            "today": date.today().isoformat(),
            "balance_units": balance_units,
            "settings": self.workflow.settings.model_dump(mode="json"),
            "candidates": sorted(
                [
                    {
                        "id": item["invoice"].id,
                        "invoice_hash": invoice_fingerprint(item["invoice"]),
                        "evidence_hash": item.get("evidence_hash"),
                        "action": item["decision_action"],
                        "approval": (approvals or {}).get(
                            item["invoice"].id, self.workflow.store.get_approval(item["invoice"].id)
                        ),
                    }
                    for item in ranked
                ],
                key=lambda item: item["id"],
            ),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()

    def _order(self, payable: list[dict], balance_units: int, reserve_units: int) -> tuple[list[dict], list[dict]]:
        """Let a planner reorder the queue when it answers usefully; otherwise keep the fast order."""
        if self.planner is None or len(payable) < 2:
            return payable, []
        summary = [
            {
                "invoice_id": item["invoice"].id,
                "supplier_id": item["invoice"].supplier_id,
                "business_priority": "critical_supplier"
                if item["invoice"].supplier_id in self.workflow.settings.critical_supplier_ids
                else "standard",
                "amount_usdc": units_to_usdc(item["amount_units"]),
                "due_date": item["invoice"].due_date.isoformat(),
                "discount_percent": item["invoice"].discount_percent,
                "discount_deadline": item["invoice"].discount_deadline.isoformat()
                if item["invoice"].discount_deadline
                else None,
                "fast_reasons": list(item["reasons"]),
            }
            for item in payable
        ]
        try:
            order_ids, trace = self.planner.order_payables(summary, balance_units, reserve_units)
        except Exception:
            return payable, [{"task": "order_payables", "outcome": "unavailable"}]
        if order_ids is None:
            return payable, [trace]
        # Validate at the money-facing boundary as well as in the HTTP adapter. An injected
        # planner must not smuggle in amounts, unknown IDs, omissions or duplicate obligations.
        from .deliberation import parse_order

        try:
            validated, problem = parse_order(
                json.dumps(
                    {"order": [{"invoice_id": invoice_id, "reason": reason} for invoice_id, reason in order_ids]}
                ),
                [item["invoice"].id for item in payable],
            )
        except (TypeError, ValueError):
            validated, problem = None, "invalid_entry"
        if validated is None:
            return payable, [{"task": "order_payables", "outcome": f"rejected:{problem}"}]
        order_ids = validated
        trace = {**trace, "outcome": "used"}
        by_id = {item["invoice"].id: item for item in payable}
        reordered = [dict(by_id[invoice_id]) for invoice_id, _reason in order_ids]
        for position, (_invoice_id, reason) in enumerate(order_ids):
            reordered[position]["reason"] = reason
        return reordered, [trace]


def _blocked(invoice: InvoiceRecord, detail_code: str, reason: str, decision_action: str | None = None) -> dict:
    """An invoice present in the plan but not payable, with why.

    ``code`` is the plan-level status and ``detail_code`` records the specific cause (the
    policy's action, or unavailable evidence), so a reader sees both.
    """
    return {
        "invoice": invoice,
        "decision_action": decision_action,
        "reason": reason,
        "code": EXCLUDED_NOT_ELIGIBLE,
        "detail_code": detail_code,
        "eligible": False,
        "sort_key": None,
    }


def plan_digest(plan: PaymentPlan) -> str:
    """Stable digest of a plan, so a reviewer can tell whether the advice changed."""
    return hashlib.sha256(json.dumps(plan.to_dict(), sort_keys=True).encode()).hexdigest()


__all__ = [
    "EXCLUDED_BELOW_RESERVE",
    "EXCLUDED_EVIDENCE_UNAVAILABLE",
    "EXCLUDED_NOT_ELIGIBLE",
    "PaymentPlan",
    "PaymentPrioritiser",
    "PlanEntry",
    "allocate",
    "plan_digest",
    "rank_key",
    "rank_reasons",
    "USDC_SCALE",
]
